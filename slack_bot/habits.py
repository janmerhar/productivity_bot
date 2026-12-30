from __future__ import annotations

import json
from datetime import UTC, datetime
from threading import Lock

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from schemas.habits import HabitChanges, HabitCompletion, HabitCreate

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
        }
    )
    try:
        document["_id"] = db.habits.insert_one(document).inserted_id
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
    now: datetime | None = None,
) -> dict:
    habit = _owned_habit(db, owner, habit_id)
    if habit is None or _doc_revision(habit) != revision:
        raise SlackHabitError(STALE_HABIT_ERROR)
    changes: dict = {}
    if name is not None:
        clean_name = _clean_name(name)
        if clean_name != str(habit.get("name") or ""):
            changes["name"] = clean_name
    if description_supplied:
        clean_description = _clean_description(description)
        if clean_description != _clean_description(habit.get("description")):
            changes["description"] = clean_description
    if not changes:
        return habit
    validated = HabitChanges(**changes).model_dump(exclude_unset=True)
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
    return updated


def delete_habit(
    db: Database,
    owner: ObjectId,
    habit_id: str,
    revision: int,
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
    return deleted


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
) -> str:
    payload = {
        "team": team,
        "user": user,
        "page": normalize_page(page),
    }
    if habit_id is not None:
        payload.update({"habit": habit_id, "revision": revision})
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


def habit_list_blocks(
    habits: list[dict],
    *,
    team: str,
    user: str,
    page: int,
    has_more: bool,
    home: bool = False,
) -> list[dict]:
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
        action_value = habit_action_value(
            team, user, habit_id, revision, page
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
                "elements": [
                    _button("Show", ACTION_SHOW_HABIT, action_value),
                    _button("Edit", ACTION_EDIT_HABIT, action_value),
                    _button(
                        "Delete",
                        ACTION_DELETE_HABIT,
                        action_value,
                        style="danger",
                    ),
                ],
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
    blocks.append(
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": (
                        "Use `/pbot habits` to reopen this list or "
                        "`/pbot help` for commands."
                    ),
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
) -> list[dict]:
    habit_id = str(habit["_id"])
    revision = _doc_revision(habit)
    name = _escape(habit.get("name") or "Habit")
    description = str(habit.get("description") or "").strip()
    action_value = habit_action_value(team, user, habit_id, revision, page)
    lines = [f"*{name}*"]
    if description:
        lines.append(_escape(description))
    lines.append("Daily reminder: not configured.")
    return [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": "Habit details"},
        },
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "\n".join(lines)},
        },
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
        },
    ]


def create_habit_modal_view(
    team: str,
    user: str,
    request_id: str,
    page: int = 0,
    *,
    name: str = "",
    description: str = "",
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
        ],
    }


def edit_habit_modal_view(
    team: str,
    user: str,
    habit: dict,
    page: int = 0,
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
