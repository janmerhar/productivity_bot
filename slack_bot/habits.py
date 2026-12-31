from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime, time, timedelta
from threading import Lock
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from schemas.habits import HabitChanges, HabitCompletion, HabitCreate
from services.reminder_schedule import next_occurrence
from services.timezone_settings import normalize_timezone
from slack_bot.notifications import (
    ACTION_HABIT_DM_COMPLETE,
    ACTION_HABIT_DM_SKIP,
    ACTION_OPEN_NOTIFICATION,
    notification_action_value,
)

PAGE_SIZE = 5
MAX_PAGE = 10_000
MAX_NAME_LENGTH = 100
MAX_DESCRIPTION_LENGTH = 800

ACTION_SHOW_HABITS = "show_slack_habits"
ACTION_ADD_HABIT = "add_slack_habit"
ACTION_PREV_HABIT_PAGE = "previous_slack_habit_page"
ACTION_NEXT_HABIT_PAGE = "next_slack_habit_page"
ACTION_SHOW_HABIT = "show_slack_habit"
ACTION_EDIT_HABIT = "edit_slack_habit"
ACTION_DELETE_HABIT = "delete_slack_habit"
ACTION_BACK_TO_HABITS = "back_to_slack_habits"
ACTION_PREV_DATE_HABIT = "mark_previous_slack_habit"
ACTION_MARK_HABIT = "mark_slack_habit"

MODAL_CREATE_HABIT = "create_slack_habit_modal"
MODAL_EDIT_HABIT = "edit_slack_habit_modal"
MODAL_DELETE_HABIT = "delete_slack_habit_modal"
MODAL_PREVIOUS_HABIT = "mark_previous_slack_habit_modal"

NAME_BLOCK_ID = "habit_name_block"
NAME_ACTION_ID = "habit_name"
DESCRIPTION_BLOCK_ID = "habit_description_block"
DESCRIPTION_ACTION_ID = "habit_description"
REMINDER_BLOCK_ID = "habit_reminder_block"
REMINDER_ACTION_ID = "habit_reminder"
PREV_DATE_BLOCK_ID = "habit_previous_date_block"
PREV_DATE_ACTION_ID = "habit_previous_date"
PREV_MODE_BLOCK_ID = "habit_previous_mode_block"
PREV_MODE_ACTION_ID = "habit_previous_mode"

NAME_ERROR = "Use a single-line habit name of 1 to 100 characters."
DESCRIPTION_ERROR = "Use a description of at most 800 characters."
STALE_HABIT_ERROR = (
    "This habit changed or is unavailable. Refresh the list and try again."
)
HABIT_NOT_FOUND_ERROR = "Habit not found."
TIMEZONE_REQUIRED_MESSAGE = (
    "Set your timezone with `/pbot settings` before using local habit dates."
)
REMINDER_TIME_ERROR = "Use a 24-hour reminder time such as 08:30."
_REMINDER_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")

_indexed_databases: set[tuple[int, str]] = set()
_index_lock = Lock()


class SlackHabitError(ValueError):
    """A habit operation failed validation or its record changed."""


def current_utc() -> datetime:
    return datetime.now(UTC)


def normalize_page(page: object) -> int:
    if type(page) is not int or page < 0:
        return 0
    return min(page, MAX_PAGE)


def ensure_habit_indexes(db: Database) -> None:
    key = (id(db.client), db.name)
    if key in _indexed_databases:
        return
    with _index_lock:
        if key in _indexed_databases:
            return
        db.habits.create_index(
            [
                ("account_id", 1),
                ("scope", 1),
                ("slack_request_id", 1),
            ],
            unique=True,
            partialFilterExpression={
                "slack_request_id": {"$type": "string"},
            },
            name="habits_slack_request_unique",
        )
        _indexed_databases.add(key)


def parse_reminder_time(value: object) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip()
    if not cleaned:
        return None
    match = _REMINDER_TIME_RE.fullmatch(cleaned)
    if match is None:
        raise SlackHabitError(REMINDER_TIME_ERROR)
    return f"{int(match.group(1)):02d}:{match.group(2)}"


def saved_timezone(db: Database, owner: ObjectId) -> str | None:
    record = db.user_settings.find_one(
        {"account_id": owner},
        {"timezone": 1},
    )
    raw = record.get("timezone") if record else None
    return normalize_timezone(raw) if isinstance(raw, str) else None


def _clean_name(value: object) -> str:
    if value is None:
        raise SlackHabitError(NAME_ERROR)
    cleaned = str(value).strip()
    if (
        not cleaned
        or len(cleaned) > MAX_NAME_LENGTH
        or "\n" in cleaned
        or "\r" in cleaned
    ):
        raise SlackHabitError(NAME_ERROR)
    return cleaned


def _clean_description(value: object) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip()
    if len(cleaned) > MAX_DESCRIPTION_LENGTH:
        raise SlackHabitError(DESCRIPTION_ERROR)
    return cleaned or None


def _doc_revision(habit: dict) -> int:
    value = habit.get("revision")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _revision_match(revision: int) -> dict:
    if revision == 0:
        return {"revision": {"$in": [0, None]}}
    return {"revision": revision}


def _personal_query(owner: ObjectId) -> dict:
    return {
        "scope": "personal",
        "user_id": owner,
        "account_id": owner,
    }


def _owned_habit(
    db: Database,
    owner: ObjectId,
    habit_id: str,
) -> dict | None:
    if not isinstance(habit_id, str) or not ObjectId.is_valid(habit_id):
        return None
    return db.habits.find_one(
        {**_personal_query(owner), "_id": ObjectId(habit_id)}
    )


def _same_create(
    existing: dict,
    *,
    name: str,
    description: str | None,
) -> bool:
    return (
        str(existing.get("name") or "").strip() == name
        and _clean_description(existing.get("description")) == description
    )


def create(
    db: Database,
    owner: ObjectId,
    request_id: str,
    name: str,
    description: str | None = None,
    *,
    reminder_time: str | None = None,
    team: str | None = None,
    recipient: str | None = None,
    now: datetime | None = None,
) -> dict:
    if (
        not isinstance(request_id, str)
        or not request_id.startswith("slack:")
        or len(request_id) > 200
    ):
        raise SlackHabitError("The habit request could not be identified.")
    clean_name = _clean_name(name)
    clean_description = _clean_description(description)
    normalized_reminder = parse_reminder_time(reminder_time)
    if normalized_reminder is not None and saved_timezone(db, owner) is None:
        raise SlackHabitError(TIMEZONE_REQUIRED_MESSAGE)
    ensure_habit_indexes(db)
    existing = db.habits.find_one(
        {
            "account_id": owner,
            "scope": "personal",
            "slack_request_id": request_id,
        }
    )
    if existing is not None:
        if _same_create(existing, name=clean_name, description=clean_description):
            return existing
        raise SlackHabitError(
            "This request is already used for a different habit."
        )
    stamp = now or current_utc()
    created = stamp.astimezone(UTC).replace(microsecond=0).isoformat()
    document = HabitCreate(
        scope="personal",
        guild_id=None,
        channel_id=None,
        name=clean_name,
        description=clean_description,
        user_id=owner,
        account_id=owner,
        created=created,
    ).model_dump()
    document.update(
        {
            "revision": 0,
            "slack_request_id": request_id,
            "reminder_time": normalized_reminder,
            "slack_team": team,
            "slack_recipient": recipient,
        }
    )
    try:
        document["_id"] = db.habits.insert_one(document).inserted_id
        if normalized_reminder is not None and team and recipient:
            from slack_bot import delivery

            delivery.sync_habit_jobs(
                db,
                team=team,
                account=owner,
                recipient=recipient,
                habit=document,
                now=now,
            )
        return document
    except DuplicateKeyError:
        existing = db.habits.find_one(
            {
                "account_id": owner,
                "scope": "personal",
                "slack_request_id": request_id,
            }
        )
        if existing is not None and _same_create(
            existing,
            name=clean_name,
            description=clean_description,
        ):
            return existing
        raise SlackHabitError(
            "This request is already used for a different habit."
        ) from None


def list_habits(
    db: Database,
    owner: ObjectId,
    page: int = 0,
) -> tuple[list[dict], int, bool]:
    current = normalize_page(page)
    query = _personal_query(owner)
    rows = list(
        db.habits.find(query)
        .sort([("_id", 1)])
        .skip(current * PAGE_SIZE)
        .limit(PAGE_SIZE + 1)
    )
    if not rows and current > 0:
        current = 0
        rows = list(
            db.habits.find(query).sort([("_id", 1)]).limit(PAGE_SIZE + 1)
        )
    return rows[:PAGE_SIZE], current, len(rows) > PAGE_SIZE


def get_habit(
    db: Database,
    owner: ObjectId,
    habit_id: str,
    revision: int | None = None,
) -> dict | None:
    habit = _owned_habit(db, owner, habit_id)
    if habit is None:
        return None
    if revision is not None and _doc_revision(habit) != revision:
        return None
    return habit


def update_habit(
    db: Database,
    owner: ObjectId,
    habit_id: str,
    revision: int,
    *,
    name: str | None = None,
    description: str | None = None,
    description_supplied: bool = False,
    reminder_time: str | None = None,
    reminder_supplied: bool = False,
    team: str | None = None,
    recipient: str | None = None,
    now: datetime | None = None,
) -> dict:
    habit = _owned_habit(db, owner, habit_id)
    if habit is None or _doc_revision(habit) != revision:
        raise SlackHabitError(STALE_HABIT_ERROR)
    changes: dict = {}
    reminder_changed = False
    if name is not None:
        clean_name = _clean_name(name)
        if clean_name != str(habit.get("name") or ""):
            changes["name"] = clean_name
    if description_supplied:
        clean_description = _clean_description(description)
        if clean_description != _clean_description(habit.get("description")):
            changes["description"] = clean_description
    if reminder_supplied:
        normalized_reminder = parse_reminder_time(reminder_time)
        if normalized_reminder is not None and saved_timezone(db, owner) is None:
            raise SlackHabitError(TIMEZONE_REQUIRED_MESSAGE)
        if normalized_reminder != habit.get("reminder_time"):
            changes["reminder_time"] = normalized_reminder
            reminder_changed = True
    if not changes:
        return habit
    habit_fields = {
        key: value
        for key, value in changes.items()
        if key in ("name", "description")
    }
    validated = (
        HabitChanges(**habit_fields).model_dump(exclude_unset=True)
        if habit_fields
        else {}
    )
    if reminder_changed:
        validated["reminder_time"] = changes["reminder_time"]
    stamp = now or current_utc()
    updated = db.habits.find_one_and_update(
        {
            **_personal_query(owner),
            "_id": habit["_id"],
            **_revision_match(revision),
        },
        {
            "$set": {**validated, "updated_at": stamp.astimezone(UTC)},
            "$inc": {"revision": 1},
        },
        return_document=ReturnDocument.AFTER,
    )
    if updated is None:
        raise SlackHabitError(STALE_HABIT_ERROR)
    if team and recipient:
        from slack_bot import delivery

        delivery.sync_habit_jobs(
            db,
            team=team,
            account=owner,
            recipient=recipient,
            habit=updated,
            now=now,
        )
    return updated


def delete_habit(
    db: Database,
    owner: ObjectId,
    habit_id: str,
    revision: int,
    *,
    now: datetime | None = None,
) -> dict:
    if not isinstance(habit_id, str) or not ObjectId.is_valid(habit_id):
        raise SlackHabitError(STALE_HABIT_ERROR)
    deleted = db.habits.find_one_and_delete(
        {
            **_personal_query(owner),
            "_id": ObjectId(habit_id),
            **_revision_match(revision),
        }
    )
    if deleted is None:
        raise SlackHabitError(STALE_HABIT_ERROR)
    from slack_bot import delivery

    delivery.cancel_habit_jobs(db, habit_id, now=now)
    return deleted


def _parse_completion_datetime(value: object) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def status_on_date(
    habit: dict,
    day: date,
    timezone: str,
) -> str | None:
    zone_name = normalize_timezone(timezone)
    if zone_name is None:
        return None
    zone = ZoneInfo(zone_name)
    completions = habit.get("completitions", [])
    if not isinstance(completions, list):
        return None
    latest: tuple[datetime, str] | None = None
    for entry in completions:
        if not isinstance(entry, dict):
            continue
        mode = entry.get("mode")
        if mode not in ("complete", "skip", "incomplete"):
            continue
        parsed = _parse_completion_datetime(entry.get("timestamp"))
        if parsed is None or parsed.astimezone(zone).date() != day:
            continue
        if latest is None or parsed >= latest[0]:
            latest = (parsed, str(mode))
    return latest[1] if latest else None


def recent_history(
    habit: dict,
    timezone: str,
    *,
    today: date,
    days: int = 7,
) -> list[tuple[date, str]]:
    days = max(1, min(days, 31))
    statuses: list[tuple[date, str]] = []
    for offset in range(days - 1, -1, -1):
        day = today - timedelta(days=offset)
        statuses.append(
            (day, status_on_date(habit, day, timezone) or "incomplete")
        )
    return statuses


def mark(
    db: Database,
    owner: ObjectId,
    habit_id: str,
    day: date,
    mode: str,
    revision: int,
    *,
    timezone: str | None = None,
    now: datetime | None = None,
    team: str | None = None,
    recipient: str | None = None,
) -> dict:
    habit = _owned_habit(db, owner, habit_id)
    if habit is None or _doc_revision(habit) != revision:
        raise SlackHabitError(STALE_HABIT_ERROR)
    if not isinstance(day, date) or isinstance(day, datetime):
        raise SlackHabitError("Choose a valid local date.")
    if mode not in ("complete", "skip", "incomplete"):
        raise SlackHabitError("Choose complete, skip, or incomplete.")
    zone_name = normalize_timezone(timezone) if isinstance(timezone, str) else saved_timezone(db, owner)
    if zone_name is None:
        raise SlackHabitError(TIMEZONE_REQUIRED_MESSAGE)
    try:
        zone = ZoneInfo(zone_name)
    except (ValueError, ZoneInfoNotFoundError):
        raise SlackHabitError(TIMEZONE_REQUIRED_MESSAGE) from None
    stamp = now or current_utc()
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    local_now = stamp.astimezone(zone)
    if day > local_now.date():
        raise SlackHabitError("Habit records cannot be in the future.")
    if status_on_date(habit, day, zone_name) == mode:
        return habit
    if day == local_now.date():
        local_stamp = local_now.replace(microsecond=0)
    else:
        local_stamp = datetime.combine(
            day,
            time(hour=12),
            tzinfo=zone,
        )
    entry = HabitCompletion(
        timestamp=local_stamp.isoformat(),
        mode=mode,
    ).model_dump()
    updated = db.habits.find_one_and_update(
        {
            **_personal_query(owner),
            "_id": habit["_id"],
            **_revision_match(revision),
        },
        {
            "$push": {"completitions": entry},
            "$set": {"updated_at": stamp.astimezone(UTC)},
            "$inc": {"revision": 1},
        },
        return_document=ReturnDocument.AFTER,
    )
    if updated is None:
        raise SlackHabitError(STALE_HABIT_ERROR)
    if team and recipient:
        from slack_bot import delivery

        delivery.sync_habit_jobs(
            db,
            team=team,
            account=owner,
            recipient=recipient,
            habit=updated,
            now=stamp,
            suppress_today=(
                day == local_now.date() and mode in ("complete", "skip")
            ),
        )
    return updated


def next_local_prompt(
    reminder_time: str,
    timezone: str,
    after: datetime,
    *,
    next_day: bool = False,
) -> datetime | None:
    normalized = parse_reminder_time(reminder_time)
    zone_name = normalize_timezone(timezone)
    if normalized is None or zone_name is None:
        return None
    hour, minute = (int(part) for part in normalized.split(":"))
    try:
        return next_occurrence(
            {
                "cron": f"{minute} {hour} * * *",
                "timezone": zone_name,
            },
            after,
        )
    except Exception:
        return None


def _action_value(payload: dict) -> str:
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def _parse_json(raw: object) -> dict | None:
    if not isinstance(raw, str) or not raw or len(raw) > 3000:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def habit_action_value(
    team: str,
    user: str,
    habit_id: str | None = None,
    revision: int = 0,
    page: int = 0,
    *,
    day: str | None = None,
    mode: str | None = None,
    surface: str | None = None,
) -> str:
    payload = {
        "team": team,
        "user": user,
        "page": normalize_page(page),
    }
    if habit_id is not None:
        payload.update({"habit": habit_id, "revision": revision})
    if day is not None and mode is not None:
        payload.update({"day": day, "mode": mode})
    if surface == "list":
        payload["surface"] = "list"
    return _action_value(payload)


def page_action_value(team: str, user: str, page: int) -> str:
    return _action_value(
        {
            "team": team,
            "user": user,
            "page": normalize_page(page),
        }
    )


def parse_habit_action(
    raw: object,
    *,
    require_habit: bool = True,
) -> dict | None:
    payload = _parse_json(raw)
    if payload is None:
        return None
    team = payload.get("team")
    user = payload.get("user")
    page = payload.get("page")
    if (
        not isinstance(team, str)
        or not team
        or not isinstance(user, str)
        or not user
        or type(page) is not int
        or page < 0
    ):
        return None
    parsed = {
        "team": team,
        "user": user,
        "page": normalize_page(page),
        "habit": None,
        "revision": None,
    }
    if require_habit:
        habit = payload.get("habit")
        revision = payload.get("revision")
        if (
            not isinstance(habit, str)
            or not ObjectId.is_valid(habit)
            or type(revision) is not int
            or revision < 0
        ):
            return None
        parsed["habit"] = habit
        parsed["revision"] = revision
    return parsed


def parse_mark_action(raw: object) -> dict | None:
    payload = _parse_json(raw)
    if payload is None:
        return None
    parsed = parse_habit_action(raw)
    if parsed is None:
        return None
    day = payload.get("day")
    mode = payload.get("mode")
    if (
        not isinstance(day, str)
        or len(day) != 10
        or mode not in ("complete", "skip", "incomplete")
    ):
        return None
    surface = payload.get("surface")
    if surface not in (None, "list"):
        return None
    try:
        parsed_day = date.fromisoformat(day)
    except ValueError:
        return None
    parsed.update({"day": parsed_day, "mode": mode, "surface": surface})
    return parsed


def modal_metadata(
    team: str,
    user: str,
    page: int = 0,
    *,
    habit_id: str | None = None,
    revision: int | None = None,
    request_id: str | None = None,
) -> str:
    payload: dict = {
        "team": team,
        "user": user,
        "page": normalize_page(page),
    }
    if habit_id is not None:
        payload["habit"] = habit_id
    if revision is not None:
        payload["revision"] = revision
    if request_id is not None:
        payload["request_id"] = request_id
    return _action_value(payload)


def parse_modal_metadata(
    raw: object,
    *,
    require_habit: bool = False,
    require_request: bool = False,
) -> dict | None:
    payload = _parse_json(raw)
    if payload is None:
        return None
    team = payload.get("team")
    user = payload.get("user")
    page = payload.get("page")
    if (
        not isinstance(team, str)
        or not team
        or not isinstance(user, str)
        or not user
        or type(page) is not int
        or page < 0
    ):
        return None
    parsed = {
        "team": team,
        "user": user,
        "page": normalize_page(page),
        "habit": payload.get("habit"),
        "revision": payload.get("revision"),
        "request_id": payload.get("request_id"),
    }
    if require_habit and (
        not isinstance(parsed["habit"], str)
        or not ObjectId.is_valid(parsed["habit"])
        or type(parsed["revision"]) is not int
        or parsed["revision"] < 0
    ):
        return None
    if require_request and (
        not isinstance(parsed["request_id"], str)
        or not parsed["request_id"].startswith("slack:")
        or len(parsed["request_id"]) > 200
    ):
        return None
    return parsed


def _button(
    text: str,
    action_id: str,
    value: str,
    *,
    style: str | None = None,
) -> dict:
    button = {
        "type": "button",
        "text": {"type": "plain_text", "text": text},
        "action_id": action_id,
        "value": value,
    }
    if style is not None:
        button["style"] = style
    return button


def _escape(value: object) -> str:
    import html

    return html.escape(str(value or ""), quote=False)


def _status_label(status: str | None) -> str:
    if status == "complete":
        return "Complete"
    if status == "skip":
        return "Skipped"
    return "Not marked"


def habit_list_blocks(
    habits: list[dict],
    *,
    team: str,
    user: str,
    page: int,
    has_more: bool,
    home: bool = False,
    timezone: str | None = None,
    today: date | None = None,
) -> list[dict]:
    zone_name = normalize_timezone(timezone) if isinstance(timezone, str) else None
    clock_day = (
        today
        if zone_name is not None
        and isinstance(today, date)
        and not isinstance(today, datetime)
        else None
    )
    where = "private home" if home else "private habits"
    blocks: list[dict] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": "Private habits"},
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"Your {where}. Add a habit or choose one to manage it.",
            },
        },
        {
            "type": "actions",
            "elements": [
                _button(
                    "Add habit",
                    ACTION_ADD_HABIT,
                    page_action_value(team, user, page),
                    style="primary",
                )
            ],
        },
    ]
    if not habits:
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "No private habits yet.",
                },
            }
        )
    for habit in habits:
        habit_id = str(habit["_id"])
        revision = _doc_revision(habit)
        name = _escape(habit.get("name") or "Habit")
        description = str(habit.get("description") or "").strip()
        detail = f"*{name}*"
        if description:
            detail += f"\n{_escape(description)[:500]}"
        status = (
            status_on_date(habit, clock_day, zone_name)
            if clock_day is not None and zone_name is not None
            else None
        )
        if clock_day is not None:
            detail += f"\nToday: {_status_label(status)}"
        action_value = habit_action_value(
            team, user, habit_id, revision, page
        )
        elements = [_button("Show", ACTION_SHOW_HABIT, action_value)]
        if clock_day is not None:
            elements.extend(
                [
                    _button(
                        "Complete",
                        ACTION_MARK_HABIT,
                        habit_action_value(
                            team,
                            user,
                            habit_id,
                            revision,
                            page,
                            day=clock_day.isoformat(),
                            mode="complete",
                            surface="list",
                        ),
                        style="primary",
                    ),
                    _button(
                        "Skip",
                        ACTION_MARK_HABIT,
                        habit_action_value(
                            team,
                            user,
                            habit_id,
                            revision,
                            page,
                            day=clock_day.isoformat(),
                            mode="skip",
                            surface="list",
                        ),
                    ),
                ]
            )
        elements.extend(
            [
                _button("Edit", ACTION_EDIT_HABIT, action_value),
                _button(
                    "Delete",
                    ACTION_DELETE_HABIT,
                    action_value,
                    style="danger",
                ),
            ]
        )
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": detail},
            }
        )
        blocks.append(
            {
                "type": "actions",
                "elements": elements,
            }
        )
    page_buttons = []
    if page > 0:
        page_buttons.append(
            _button(
                "Previous",
                ACTION_PREV_HABIT_PAGE,
                page_action_value(team, user, page - 1),
            )
        )
    if has_more:
        page_buttons.append(
            _button(
                "Next",
                ACTION_NEXT_HABIT_PAGE,
                page_action_value(team, user, page + 1),
            )
        )
    if page_buttons:
        blocks.append({"type": "actions", "elements": page_buttons})
    context_text = (
        "Use `/pbot habits` to reopen this list or "
        "`/pbot help` for commands."
    )
    if clock_day is None:
        context_text += f"\n{TIMEZONE_REQUIRED_MESSAGE}"
    blocks.append(
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": context_text,
                }
            ],
        }
    )
    return blocks


def habit_detail_blocks(
    habit: dict,
    *,
    team: str,
    user: str,
    page: int,
    timezone: str | None = None,
    today: date | None = None,
    now: datetime | None = None,
) -> list[dict]:
    habit_id = str(habit["_id"])
    revision = _doc_revision(habit)
    name = _escape(habit.get("name") or "Habit")
    description = str(habit.get("description") or "").strip()
    action_value = habit_action_value(team, user, habit_id, revision, page)
    lines = [f"*{name}*"]
    if description:
        lines.append(_escape(description))
    reminder_time = habit.get("reminder_time")
    zone_name = normalize_timezone(timezone) if isinstance(timezone, str) else None
    stamp = now or current_utc()
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    local_today = today
    if zone_name is not None and local_today is None:
        local_today = stamp.astimezone(ZoneInfo(zone_name)).date()
    status = (
        status_on_date(habit, local_today, zone_name)
        if zone_name is not None and local_today is not None
        else None
    )
    if reminder_time:
        zone_text = f" ({zone_name})" if zone_name else ""
        lines.append(f"Daily reminder: {reminder_time}{zone_text}")
    else:
        lines.append("Daily reminder: not configured.")
    if zone_name is not None and local_today is not None:
        lines.append(f"Today ({local_today.isoformat()}): {status or 'incomplete'}")
        history = recent_history(
            habit,
            zone_name,
            today=local_today,
            days=7,
        )
        history_text = ", ".join(
            f"{day.strftime('%b %d')} {state}" for day, state in history
        )
        lines.append(f"Recent history: {history_text}")
    else:
        lines.append(TIMEZONE_REQUIRED_MESSAGE)
    blocks: list[dict] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": "Habit details"},
        },
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "\n".join(lines)},
        },
    ]
    if zone_name is not None and local_today is not None:
        mark_elements = [
            _button(
                label,
                ACTION_MARK_HABIT,
                habit_action_value(
                    team,
                    user,
                    habit_id,
                    revision,
                    page,
                    day=local_today.isoformat(),
                    mode=mode,
                ),
                style=style,
            )
            for label, mode, style in (
                ("Complete", "complete", "primary"),
                ("Skip", "skip", None),
                ("Incomplete", "incomplete", None),
            )
        ]
        mark_elements.append(
            _button(
                "Previous date",
                ACTION_PREV_DATE_HABIT,
                action_value,
            )
        )
        blocks.append({"type": "actions", "elements": mark_elements})
    blocks.append(
        {
            "type": "actions",
            "elements": [
                _button("Edit", ACTION_EDIT_HABIT, action_value),
                _button(
                    "Delete",
                    ACTION_DELETE_HABIT,
                    action_value,
                    style="danger",
                ),
                _button(
                    "Back",
                    ACTION_BACK_TO_HABITS,
                    page_action_value(team, user, page),
                ),
            ],
        }
    )
    return blocks


def habit_checkin_blocks(
    habit: dict,
    *,
    team: str,
    user: str,
    prompted_day: date,
    timezone: str,
    today: date | None = None,
) -> tuple[str, list[dict]]:
    habit_id = str(habit["_id"])
    revision = _doc_revision(habit)
    name = _escape(habit.get("name") or "Habit")
    status = status_on_date(habit, prompted_day, timezone)
    label = _status_label(status)
    late = (
        today is not None
        and prompted_day < today
    )
    text = (
        f"Habit check-in for {prompted_day.isoformat()}: {name}\n"
        f"Status: {label}."
    )
    lines = [
        f"*Habit check-in for {prompted_day.isoformat()}:* {name}",
        f"Status: {label}.",
    ]
    if late:
        text += f" Late prompt: local date is {today.isoformat()}."
        lines.append(f"Late prompt: local date is {today.isoformat()}.")
    value = notification_action_value(
        "habit",
        team,
        user,
        habit_id,
        occurrence=prompted_day.isoformat(),
        revision=revision,
    )
    blocks = [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "\n".join(lines)},
        },
        {
            "type": "actions",
            "elements": [
                _button(
                    "Complete",
                    ACTION_HABIT_DM_COMPLETE,
                    value,
                    style="primary",
                ),
                _button("Skip", ACTION_HABIT_DM_SKIP, value),
                _button("Open habit", ACTION_OPEN_NOTIFICATION, value),
            ],
        },
    ]
    return text, blocks


def create_habit_modal_view(
    team: str,
    user: str,
    request_id: str,
    page: int = 0,
    *,
    name: str = "",
    description: str = "",
    reminder_time: str = "",
    timezone: str | None = None,
) -> dict:
    name_element: dict = {
        "type": "plain_text_input",
        "action_id": NAME_ACTION_ID,
        "min_length": 1,
        "max_length": MAX_NAME_LENGTH,
    }
    if name:
        name_element["initial_value"] = name
    desc_element: dict = {
        "type": "plain_text_input",
        "action_id": DESCRIPTION_ACTION_ID,
        "multiline": True,
        "max_length": MAX_DESCRIPTION_LENGTH,
    }
    if description:
        desc_element["initial_value"] = description
    reminder_element: dict = {
        "type": "plain_text_input",
        "action_id": REMINDER_ACTION_ID,
        "max_length": 5,
        "placeholder": {"type": "plain_text", "text": "08:30"},
    }
    if reminder_time:
        reminder_element["initial_value"] = reminder_time
    reminder_hint = (
        f"Optional daily 24-hour HH:MM in {timezone}."
        if timezone
        else "Optional daily 24-hour HH:MM. Set `/pbot settings` first."
    )
    return {
        "type": "modal",
        "callback_id": MODAL_CREATE_HABIT,
        "private_metadata": modal_metadata(
            team, user, page, request_id=request_id
        ),
        "title": {"type": "plain_text", "text": "Add habit"},
        "submit": {"type": "plain_text", "text": "Create"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "input",
                "block_id": NAME_BLOCK_ID,
                "label": {"type": "plain_text", "text": "Name"},
                "element": name_element,
            },
            {
                "type": "input",
                "block_id": DESCRIPTION_BLOCK_ID,
                "label": {"type": "plain_text", "text": "Description"},
                "optional": True,
                "element": desc_element,
            },
            {
                "type": "input",
                "block_id": REMINDER_BLOCK_ID,
                "label": {"type": "plain_text", "text": "Daily reminder"},
                "hint": {"type": "plain_text", "text": reminder_hint},
                "optional": True,
                "element": reminder_element,
            },
        ],
    }


def edit_habit_modal_view(
    team: str,
    user: str,
    habit: dict,
    page: int = 0,
    *,
    timezone: str | None = None,
) -> dict:
    habit_id = str(habit["_id"])
    revision = _doc_revision(habit)
    name_element = {
        "type": "plain_text_input",
        "action_id": NAME_ACTION_ID,
        "min_length": 1,
        "max_length": MAX_NAME_LENGTH,
        "initial_value": str(habit.get("name") or ""),
    }
    desc_element: dict = {
        "type": "plain_text_input",
        "action_id": DESCRIPTION_ACTION_ID,
        "multiline": True,
        "max_length": MAX_DESCRIPTION_LENGTH,
    }
    description = str(habit.get("description") or "")
    if description:
        desc_element["initial_value"] = description
    reminder_element = {
        "type": "plain_text_input",
        "action_id": REMINDER_ACTION_ID,
        "max_length": 5,
        "placeholder": {"type": "plain_text", "text": "08:30"},
    }
    reminder_time = habit.get("reminder_time")
    if isinstance(reminder_time, str) and reminder_time:
        reminder_element["initial_value"] = reminder_time
    reminder_hint = (
        f"Optional daily 24-hour HH:MM in {timezone}. Clear it to disable."
        if timezone
        else "Optional daily 24-hour HH:MM. Set `/pbot settings` first."
    )
    return {
        "type": "modal",
        "callback_id": MODAL_EDIT_HABIT,
        "private_metadata": modal_metadata(
            team,
            user,
            page,
            habit_id=habit_id,
            revision=revision,
        ),
        "title": {"type": "plain_text", "text": "Edit habit"},
        "submit": {"type": "plain_text", "text": "Save"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "input",
                "block_id": NAME_BLOCK_ID,
                "label": {"type": "plain_text", "text": "Name"},
                "element": name_element,
            },
            {
                "type": "input",
                "block_id": DESCRIPTION_BLOCK_ID,
                "label": {"type": "plain_text", "text": "Description"},
                "optional": True,
                "element": desc_element,
            },
            {
                "type": "input",
                "block_id": REMINDER_BLOCK_ID,
                "label": {"type": "plain_text", "text": "Daily reminder"},
                "hint": {"type": "plain_text", "text": reminder_hint},
                "optional": True,
                "element": reminder_element,
            },
        ],
    }


def delete_habit_modal_view(
    team: str,
    user: str,
    habit: dict,
    page: int = 0,
) -> dict:
    name = _escape(habit.get("name") or "Habit")
    return {
        "type": "modal",
        "callback_id": MODAL_DELETE_HABIT,
        "private_metadata": modal_metadata(
            team,
            user,
            page,
            habit_id=str(habit["_id"]),
            revision=_doc_revision(habit),
        ),
        "title": {"type": "plain_text", "text": "Delete habit"},
        "submit": {"type": "plain_text", "text": "Delete"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"Delete *{name}* permanently?\n"
                        "This also removes its history."
                    ),
                },
            }
        ],
    }


def _submitted_element(view: object, block_id: str, action_id: str) -> dict:
    if not isinstance(view, dict):
        return {}
    try:
        value = view["state"]["values"][block_id][action_id]
    except (KeyError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def submitted_habit_fields(view: object) -> tuple[str, str]:
    name = _submitted_element(view, NAME_BLOCK_ID, NAME_ACTION_ID).get("value")
    description = _submitted_element(
        view, DESCRIPTION_BLOCK_ID, DESCRIPTION_ACTION_ID
    ).get("value")
    return (
        name if isinstance(name, str) else "",
        description if isinstance(description, str) else "",
    )


def submitted_reminder_time(view: object) -> str:
    value = _submitted_element(
        view, REMINDER_BLOCK_ID, REMINDER_ACTION_ID
    ).get("value")
    return value if isinstance(value, str) else ""


def previous_habit_modal_view(
    team: str,
    user: str,
    habit: dict,
    page: int = 0,
) -> dict:
    return {
        "type": "modal",
        "callback_id": MODAL_PREVIOUS_HABIT,
        "private_metadata": modal_metadata(
            team,
            user,
            page,
            habit_id=str(habit["_id"]),
            revision=_doc_revision(habit),
        ),
        "title": {"type": "plain_text", "text": "Mark previous day"},
        "submit": {"type": "plain_text", "text": "Save"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "input",
                "block_id": PREV_DATE_BLOCK_ID,
                "label": {"type": "plain_text", "text": "Local date"},
                "element": {
                    "type": "datepicker",
                    "action_id": PREV_DATE_ACTION_ID,
                    "placeholder": {
                        "type": "plain_text",
                        "text": "Choose a date",
                    },
                },
            },
            {
                "type": "input",
                "block_id": PREV_MODE_BLOCK_ID,
                "label": {"type": "plain_text", "text": "Result"},
                "element": {
                    "type": "static_select",
                    "action_id": PREV_MODE_ACTION_ID,
                    "options": [
                        {
                            "text": {"type": "plain_text", "text": label},
                            "value": mode,
                        }
                        for label, mode in (
                            ("Complete", "complete"),
                            ("Skip", "skip"),
                            ("Incomplete", "incomplete"),
                        )
                    ],
                },
            },
        ],
    }


def submitted_previous_fields(view: object) -> tuple[date | None, str]:
    date_value = _submitted_element(
        view, PREV_DATE_BLOCK_ID, PREV_DATE_ACTION_ID
    ).get("selected_date")
    selected = None
    if isinstance(date_value, str):
        try:
            selected = date.fromisoformat(date_value)
        except ValueError:
            selected = None
    mode_value = _submitted_element(
        view, PREV_MODE_BLOCK_ID, PREV_MODE_ACTION_ID
    ).get("selected_option")
    mode = (
        mode_value.get("value")
        if isinstance(mode_value, dict)
        else None
    )
    return selected, mode if isinstance(mode, str) else ""
