import copy
import re
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from threading import Lock
from typing import Annotated, Literal, TypedDict

from bson import ObjectId
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field
from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from mcp_tools import habit_jobs
from mcp_tools.account import todo_account
from mcp_tools.auth import Identity
from mcp_tools.common import (
    CREATE,
    DESTRUCTIVE,
    Confirm,
    Limit,
    Offset,
    READ,
    RequestId,
    Revision,
    UPDATE,
)
from schemas.habits import HabitCompletion, HabitCreate
from services.timezone_settings import normalize_timezone, resolve_timezone


_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_REMINDER_TIME = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_indexed_databases: set[tuple[int, str]] = set()
_index_lock = Lock()


class Habit(TypedDict):
    id: str
    revision: int
    name: str
    description: str | None
    created: str | None
    today_status: str | None
    recent_progress: list[str]
    reminder_time: str | None
    timezone: str | None


class HabitPage(TypedDict):
    items: list[Habit]
    has_more: bool


class DeletedHabit(TypedDict):
    deleted_id: str


HabitId = Annotated[
    str,
    Field(description="Personal habit ID from list_habits or a habit mutation."),
]
HabitName = Annotated[
    str,
    Field(
        min_length=1,
        max_length=100,
        description="Habit name, trimmed before saving.",
    ),
]
OptionalHabitName = Annotated[
    HabitName | None,
    Field(description="Updated habit name; omit to keep the current name."),
]
_HABIT_DESCRIPTION_DESCRIPTION = "Optional details. Use an empty string on update to clear."
HabitDescription = Annotated[
    str,
    Field(max_length=800, description=_HABIT_DESCRIPTION_DESCRIPTION),
]
OptionalHabitDescription = Annotated[
    HabitDescription | None,
    Field(description=_HABIT_DESCRIPTION_DESCRIPTION),
]
_REMINDER_TIME_DESCRIPTION = (
    "Daily 24-hour reminder time HH:MM. Use an empty string on update to clear."
)
ReminderTime = Annotated[
    str,
    Field(
        max_length=5,
        pattern=r"^(?:(?:[01]?\d|2[0-3]):[0-5]\d)?$",
        description=_REMINDER_TIME_DESCRIPTION,
    ),
]
OptionalReminderTime = Annotated[
    ReminderTime | None,
    Field(description=_REMINDER_TIME_DESCRIPTION),
]
_TIMEZONE_DESCRIPTION = "IANA timezone name, such as Europe/Ljubljana."
Timezone = Annotated[
    str,
    Field(min_length=1, max_length=100, description=_TIMEZONE_DESCRIPTION),
]
OptionalTimezone = Annotated[
    Timezone | None,
    Field(description=_TIMEZONE_DESCRIPTION),
]
_RECORDED_AT_DESCRIPTION = (
    "Optional past YYYY-MM-DD date or offset-aware ISO 8601 timestamp; omit for now."
)
RecordedAt = Annotated[
    str,
    Field(description=_RECORDED_AT_DESCRIPTION),
]
OptionalRecordedAt = Annotated[
    RecordedAt | None,
    Field(description=_RECORDED_AT_DESCRIPTION),
]
HabitListStatus = Annotated[
    Literal["all", "incomplete", "skipped"],
    Field(description="Filter by today's status: all, incomplete, or skipped."),
]
HabitSort = Annotated[
    Literal["ascending", "descending"],
    Field(description="Sort by creation time, oldest first or newest first."),
]
HabitMarkStatus = Annotated[
    Literal["complete", "skip", "incomplete"],
    Field(description="Daily result to record for the habit."),
]


def _ensure_indexes(db: Database) -> None:
    key = (id(db.client), db.name)
    if key in _indexed_databases:
        return
    with _index_lock:
        if key in _indexed_databases:
            return
        db.habits.create_index(
            [("user_id", 1), ("mcp_request_id", 1)],
            unique=True,
            partialFilterExpression={"mcp_request_id": {"$exists": True}},
            name="habits_mcp_request_unique",
        )
        _indexed_databases.add(key)


def _saved_timezone(
    settings_db: Database,
    owner_key: int | ObjectId | None,
    account: ObjectId | None,
) -> str | None:
    if owner_key is None:
        return None
    query = (
        {"user_id": owner_key}
        if isinstance(owner_key, int)
        else {"account_id": account}
    )
    record = settings_db.user_settings.find_one(query, {"timezone": 1})
    raw = record.get("timezone") if record else None
    return normalize_timezone(raw) if isinstance(raw, str) else None


def _clean_name(value: str) -> str:
    cleaned = value.strip()
    if (
        not cleaned
        or len(cleaned) > 100
        or "\n" in cleaned
        or "\r" in cleaned
    ):
        raise ToolError("Provide a single-line habit name of 1 to 100 characters.")
    return cleaned


def _clean_description(value: str | None) -> str | None:
    return (value or "").strip() or None


def _parse_reminder_time(value: str) -> time:
    match = _REMINDER_TIME.fullmatch(value.strip())
    if match is None:
        raise ToolError("Use a 24-hour reminder time such as 08:30.")
    return time(hour=int(match.group(1)), minute=int(match.group(2)))


def _resolve_timezone_input(value: str | None) -> str:
    resolved = resolve_timezone(value or "")
    if resolved is None:
        raise ToolError("Use a valid IANA timezone, such as Europe/Ljubljana.")
    return resolved


def _doc_revision(habit: dict) -> int:
    value = habit.get("revision")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _revision_match(revision: int) -> dict:
    if revision == 0:
        return {"revision": {"$in": [0, None]}}
    return {"revision": revision}


def _personal_query(owner_key: int | ObjectId) -> dict:
    return {"scope": "personal", "user_id": owner_key}


def _owned_habit(db: Database, owner_key: int | ObjectId | None, habit_id: str) -> dict:
    if owner_key is None or not isinstance(habit_id, str) or not ObjectId.is_valid(habit_id):
        raise ToolError("Habit not found.")
    habit = db.habits.find_one({
        **_personal_query(owner_key),
        "_id": ObjectId(habit_id),
    })
    if habit is None:
        raise ToolError("Habit not found.")
    return habit


def _revisioned_update(
    db: Database,
    habit: dict,
    owner_key: int | ObjectId,
    update: dict,
) -> dict:
    updated = db.habits.find_one_and_update(
        {
            **_personal_query(owner_key),
            "_id": habit["_id"],
            **_revision_match(_doc_revision(habit)),
        },
        update,
        return_document=ReturnDocument.AFTER,
    )
    if updated is None:
        raise ToolError("Habit changed. Refresh and retry.")
    return updated


def _parse_timestamp_local(value: object) -> datetime | None:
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
    if parsed.tzinfo is not None and parsed.utcoffset() is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


def _utc_iso(value: object) -> str | None:
    parsed = _parse_timestamp_local(value)
    if parsed is None:
        return None
    return parsed.astimezone().astimezone(UTC).isoformat()


def _status_on_date(habit: dict, day: date) -> str | None:
    completions = habit.get("completitions", [])
    if not isinstance(completions, list) or not completions:
        return None
    latest_dt: datetime | None = None
    latest_mode: str | None = None
    for entry in completions:
        if not isinstance(entry, dict):
            continue
        mode = entry.get("mode")
        timestamp = entry.get("timestamp")
        if not mode or not timestamp:
            continue
        parsed = _parse_timestamp_local(timestamp)
        if parsed is None or parsed.date() != day:
            continue
        if latest_dt is None or parsed >= latest_dt:
            latest_dt = parsed
            latest_mode = str(mode)
    return latest_mode


def _today_status(habit: dict, today: date | None = None) -> str | None:
    return _status_on_date(habit, today or datetime.now().date())


def _needs_completion_today(habit: dict, today: date | None = None) -> bool:
    return _today_status(habit, today) not in {"complete", "skip"}


def _recent_progress(
    habit: dict,
    *,
    today: date | None = None,
    days: int = 5,
) -> list[str]:
    days = max(1, days)
    current_day = today or datetime.now().date()
    created = _parse_timestamp_local(habit.get("created"))
    if created is not None:
        days_since_created = (current_day - created.date()).days
        days = max(1, min(days, days_since_created + 1))

    completions = habit.get("completitions", [])
    day_status: dict[date, tuple[datetime, str]] = {}
    if isinstance(completions, list):
        for entry in completions:
            if not isinstance(entry, dict):
                continue
            mode = entry.get("mode")
            timestamp = entry.get("timestamp")
            if not mode or not timestamp:
                continue
            parsed = _parse_timestamp_local(timestamp)
            if parsed is None:
                continue
            day = parsed.date()
            if day < current_day - timedelta(days=days - 1):
                continue
            if day > current_day:
                continue
            existing = day_status.get(day)
            if existing is None or parsed >= existing[0]:
                day_status[day] = (parsed, str(mode))

    progress: list[str] = []
    for offset in range(days - 1, -1, -1):
        day = current_day - timedelta(days=offset)
        status = day_status.get(day)
        progress.append(status[1] if status else "incomplete")
    return progress


def _parse_recorded_at(value: str | None, now: datetime) -> datetime:
    now_local = now.replace(microsecond=0)
    text = str(value or "").strip()
    if not text:
        return now_local
    if _DATE_ONLY.fullmatch(text):
        try:
            parsed = datetime.strptime(text, "%Y-%m-%d")
        except ValueError:
            raise ToolError(
                "Use a past date such as 2026-12-20 or an offset-aware ISO timestamp."
            ) from None
    else:
        raw = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            raise ToolError(
                "Use a past date such as 2026-12-20 or an offset-aware ISO timestamp."
            ) from None
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ToolError(
                "Include a UTC offset in recorded_at, or use YYYY-MM-DD."
            )
        parsed = parsed.astimezone().replace(tzinfo=None)
    parsed = parsed.replace(microsecond=0)
    if parsed > now_local:
        raise ToolError("Habit records cannot be in the future.")
    return parsed


def _public_habit(
    habit: dict,
    reminder: tuple[time | None, str | None],
    *,
    today: date | None = None,
) -> Habit:
    reminder_time, timezone = reminder
    description = str(habit.get("description") or "").strip() or None
    reminder_text = (
        f"{reminder_time.hour:02d}:{reminder_time.minute:02d}"
        if reminder_time is not None
        else None
    )
    return {
        "id": str(habit["_id"]),
        "revision": _doc_revision(habit),
        "name": str(habit.get("name") or "").strip() or "Habit",
        "description": description,
        "created": _utc_iso(habit.get("created")),
        "today_status": _today_status(habit, today),
        "recent_progress": _recent_progress(habit, today=today, days=5),
        "reminder_time": reminder_text,
        "timezone": timezone if reminder_time is not None else None,
    }


def _same_create(
    existing: dict,
    *,
    owner_key: int | ObjectId,
    name: str,
    description: str | None,
    reminder: tuple[time | None, str | None],
    existing_reminder: tuple[time | None, str | None],
) -> bool:
    return (
        existing.get("mcp_duplicate_of") is None
        and existing.get("scope") == "personal"
        and existing.get("user_id") == owner_key
        and existing.get("guild_id") is None
        and existing.get("channel_id") is None
        and str(existing.get("name") or "").strip() == name
        and _clean_description(existing.get("description")) == description
        and existing_reminder == reminder
    )


def _new_habit_document(
    *,
    owner_key: int | ObjectId,
    account_id: ObjectId,
    name: str,
    description: str | None,
    request_id: str,
) -> dict:
    created = datetime.now().isoformat()
    if isinstance(owner_key, int):
        document = HabitCreate(
            scope="personal",
            guild_id=None,
            channel_id=None,
            name=name,
            description=description,
            user_id=owner_key,
            account_id=account_id,
            created=created,
        ).model_dump()
    else:
        document = {
            "scope": "personal",
            "guild_id": None,
            "channel_id": None,
            "name": name,
            "description": description,
            "user_id": owner_key,
            "account_id": account_id,
            "created": created,
            "completitions": [],
        }
    document.update({
        "revision": 0,
        "mcp_request_id": request_id,
    })
    return document


def _reminder_for(db: Database, linked: bool, habit_id: str) -> tuple[time | None, str | None]:
    if not linked:
        return None, None
    return habit_jobs.get_habit_reminder(db, habit_id)


def register_habit_tools(
    mcp: FastMCP,
    db: Database,
    current_identity: Callable[[], Identity],
    *,
    discord_db: Database | None = None,
) -> None:
    @contextmanager
    def account(*, write=False, create=False):
        with todo_account(
            current_identity,
            db,
            discord_db,
            write=write,
            create=create,
            unavailable="Habit database unavailable.",
        ) as resolved:
            yield resolved

    @mcp.tool(title="Create Habit", annotations=CREATE)
    def create_habit(
        name: HabitName,
        request_id: RequestId,
        description: OptionalHabitDescription = None,
        reminder_time: OptionalReminderTime = None,
        timezone: OptionalTimezone = None,
    ) -> Habit:
        """Create a personal habit. Generate a fresh UUID request_id per habit and reuse it
        only for identical retries. Optional reminder_time is a daily 24-hour HH:MM time;
        linked Discord accounts schedule a DM reminder using the saved timezone by default.
        """
        clean_name = _clean_name(name)
        clean_description = _clean_description(description)
        with account(write=True, create=True) as (storage_db, owner_key, account_id):
            linked = isinstance(owner_key, int)
            reminder_text = (reminder_time or "").strip()
            timezone_text = (timezone or "").strip()
            if reminder_text:
                if not linked:
                    raise ToolError(
                        "Habit reminders require a linked Discord account."
                    )
                reminder = _parse_reminder_time(reminder_text)
                zone = _resolve_timezone_input(
                    timezone_text
                    or _saved_timezone(storage_db, owner_key, account_id)
                )
                target_reminder = (reminder, zone)
            else:
                if timezone is not None and timezone_text:
                    raise ToolError("Provide reminder_time when setting timezone.")
                target_reminder = (None, None)
            _ensure_indexes(storage_db)
            existing = storage_db.habits.find_one({
                **_personal_query(owner_key),
                "mcp_request_id": request_id,
            })
            if existing is not None:
                existing_reminder = _reminder_for(
                    storage_db, linked, str(existing["_id"]),
                )
                if _same_create(
                    existing,
                    owner_key=owner_key,
                    name=clean_name,
                    description=clean_description,
                    reminder=target_reminder,
                    existing_reminder=existing_reminder,
                ):
                    return _public_habit(existing, existing_reminder)
                raise ToolError(
                    "This request_id is already used for a different habit."
                )
            document = _new_habit_document(
                owner_key=owner_key,
                account_id=account_id,
                name=clean_name,
                description=clean_description,
                request_id=request_id,
            )
            try:
                document["_id"] = storage_db.habits.insert_one(document).inserted_id
            except DuplicateKeyError:
                existing = storage_db.habits.find_one({
                    **_personal_query(owner_key),
                    "mcp_request_id": request_id,
                })
                if existing is not None:
                    existing_reminder = _reminder_for(
                        storage_db, linked, str(existing["_id"]),
                    )
                    if _same_create(
                        existing,
                        owner_key=owner_key,
                        name=clean_name,
                        description=clean_description,
                        reminder=target_reminder,
                        existing_reminder=existing_reminder,
                    ):
                        return _public_habit(existing, existing_reminder)
                raise ToolError(
                    "This request_id is already used for a different habit."
                ) from None
            if linked and target_reminder[0] is not None:
                try:
                    habit_jobs.sync_habit_reminder(
                        storage_db,
                        str(document["_id"]),
                        account_id,
                        target_reminder[0],
                        target_reminder[1],
                    )
                except Exception:
                    storage_db.habits.delete_one({"_id": document["_id"]})
                    raise
            return _public_habit(document, target_reminder)

    @mcp.tool(title="List Habits", annotations=READ)
    def list_habits(
        status: HabitListStatus = "all",
        limit: Limit = 50,
        offset: Offset = 0,
        sort: HabitSort = "ascending",
    ) -> HabitPage:
        """List personal habits by today's status, oldest first by default. Increase offset
        by the number returned to page through results.
        """
        with account() as (storage_db, owner_key, account_id):
            if owner_key is None:
                return {"items": [], "has_more": False}
            linked = isinstance(owner_key, int)
            reminders = habit_jobs.reminder_map(storage_db) if linked else {}
            direction = 1 if sort == "ascending" else -1
            today = datetime.now().date()
            seen = 0
            page: list[Habit] = []
            cursor = storage_db.habits.find(
                _personal_query(owner_key)
            ).sort("_id", direction)
            for habit in cursor:
                if status == "incomplete" and not _needs_completion_today(habit, today):
                    continue
                if status == "skipped" and _today_status(habit, today) != "skip":
                    continue
                if seen < offset:
                    seen += 1
                    continue
                reminder = (
                    reminders.get(str(habit["_id"]), (None, None))
                    if linked
                    else (None, None)
                )
                page.append(_public_habit(habit, reminder, today=today))
                seen += 1
                if len(page) > limit:
                    break
            return {"items": page[:limit], "has_more": len(page) > limit}

    @mcp.tool(title="Get Habit", annotations=READ)
    def get_habit(habit_id: HabitId) -> Habit:
        """Get a personal habit by ID, including today's status, recent progress and reminder."""
        with account() as (storage_db, owner_key, account_id):
            habit = _owned_habit(storage_db, owner_key, habit_id)
            reminder = _reminder_for(
                storage_db,
                isinstance(owner_key, int),
                str(habit["_id"]),
            )
            return _public_habit(habit, reminder)

    @mcp.tool(title="Update Habit", annotations=UPDATE)
    def update_habit(
        habit_id: HabitId,
        name: OptionalHabitName = None,
        description: OptionalHabitDescription = None,
        reminder_time: OptionalReminderTime = None,
        timezone: OptionalTimezone = None,
    ) -> Habit:
        """Edit a personal habit. Omit unchanged fields. An empty description clears it.
        Set reminder_time to a daily HH:MM time or an empty string to clear it. Linked
        Discord accounts schedule a DM reminder; other accounts cannot set reminders.
        """
        clean_name = _clean_name(name) if name is not None else None
        clean_description = (
            _clean_description(description)
            if description is not None
            else None
        )
        with account(write=True) as (storage_db, owner_key, account_id):
            habit = _owned_habit(storage_db, owner_key, habit_id)
            linked = isinstance(owner_key, int)
            source_id = str(habit["_id"])
            existing_reminder = _reminder_for(storage_db, linked, source_id)
            reminder_supplied = reminder_time is not None or timezone is not None
            if reminder_supplied:
                if not linked:
                    if reminder_time is not None and not reminder_time.strip():
                        target_reminder = (None, None)
                    else:
                        raise ToolError(
                            "Habit reminders require a linked Discord account."
                        )
                elif reminder_time is not None:
                    if not reminder_time.strip():
                        target_reminder = (None, None)
                    else:
                        parsed_time = _parse_reminder_time(reminder_time)
                        zone = _resolve_timezone_input(
                            timezone
                            or existing_reminder[1]
                            or _saved_timezone(storage_db, owner_key, account_id)
                        )
                        target_reminder = (parsed_time, zone)
                else:
                    if existing_reminder[0] is None:
                        raise ToolError(
                            "Set reminder_time before changing the reminder timezone."
                        )
                    target_reminder = (
                        existing_reminder[0],
                        _resolve_timezone_input(timezone),
                    )
            else:
                target_reminder = existing_reminder

            final_name = clean_name if clean_name is not None else str(
                habit.get("name") or ""
            )
            final_description = (
                clean_description
                if description is not None
                else _clean_description(habit.get("description"))
            )
            changes: dict = {}
            if clean_name is not None and final_name != str(habit.get("name") or ""):
                changes["name"] = final_name
            if (
                description is not None
                and final_description != _clean_description(habit.get("description"))
            ):
                changes["description"] = final_description
            reminder_changed = (
                linked
                and reminder_supplied
                and target_reminder != existing_reminder
            )
            updated = habit
            if changes or reminder_changed:
                update = {"$inc": {"revision": 1}}
                if changes:
                    update["$set"] = changes
                updated = _revisioned_update(
                    storage_db,
                    habit,
                    owner_key,
                    update,
                )
            if reminder_changed:
                habit_jobs.sync_habit_reminder(
                    storage_db,
                    source_id,
                    updated.get("account_id") or account_id,
                    target_reminder[0],
                    target_reminder[1],
                )
            return _public_habit(updated, target_reminder if linked else (None, None))

    @mcp.tool(title="Mark Habit", annotations=UPDATE)
    def mark_habit(
        habit_id: HabitId,
        status: HabitMarkStatus = "complete",
        recorded_at: OptionalRecordedAt = None,
    ) -> Habit:
        """Record today's or a past day's habit result. Omit recorded_at for now; otherwise
        use a YYYY-MM-DD date or offset-aware ISO 8601 timestamp. Repeating the same result
        for that day leaves the habit unchanged.
        """
        now = datetime.now()
        with account(write=True) as (storage_db, owner_key, account_id):
            habit = _owned_habit(storage_db, owner_key, habit_id)
            recorded = _parse_recorded_at(recorded_at, now)
            linked = isinstance(owner_key, int)
            source_id = str(habit["_id"])
            reminder = _reminder_for(storage_db, linked, source_id)
            if _status_on_date(habit, recorded.date()) == status:
                return _public_habit(habit, reminder)
            entry = HabitCompletion(
                timestamp=recorded.isoformat(),
                mode=status,
            ).model_dump()
            updated = _revisioned_update(
                storage_db,
                habit,
                owner_key,
                {
                    "$push": {"completitions": entry},
                    "$inc": {"revision": 1},
                },
            )
            return _public_habit(updated, reminder)

    @mcp.tool(title="Delete Habit", annotations=DESTRUCTIVE)
    def delete_habit(
        habit_id: HabitId,
        revision: Revision,
        confirm: Confirm = False,
    ) -> DeletedHabit:
        """Permanently delete a personal habit and its reminder. Show it and ask for explicit
        confirmation first, then pass its revision and confirm=true.
        """
        with account(write=True) as (storage_db, owner_key, account_id):
            habit = _owned_habit(storage_db, owner_key, habit_id)
            if not confirm:
                raise ToolError("Confirm permanent deletion of this specific habit first.")
            if revision != _doc_revision(habit):
                raise ToolError("Habit changed. Refresh and confirm deletion again.")
            result = storage_db.habits.delete_one({
                **_personal_query(owner_key),
                "_id": habit["_id"],
                **_revision_match(_doc_revision(habit)),
            })
            if not result.deleted_count:
                raise ToolError("Habit changed. Refresh and confirm deletion again.")
            if isinstance(owner_key, int):
                habit_jobs.delete_habit_tasks(storage_db, habit_id)
            return {"deleted_id": habit_id}

    @mcp.tool(title="Duplicate Habit", annotations=CREATE)
    def duplicate_habit(habit_id: HabitId, request_id: RequestId) -> Habit:
        """Duplicate a personal habit without its completion history, preserving its name,
        description and reminder. Generate a fresh request_id per duplicate and reuse it
        only for identical retries.
        """
        with account(write=True) as (storage_db, owner_key, account_id):
            source = _owned_habit(storage_db, owner_key, habit_id)
            source_id = str(source["_id"])
            linked = isinstance(owner_key, int)
            _ensure_indexes(storage_db)
            existing = storage_db.habits.find_one({
                **_personal_query(owner_key),
                "mcp_request_id": request_id,
            })
            if existing is not None:
                if existing.get("mcp_duplicate_of") == source_id:
                    reminder = _reminder_for(
                        storage_db, linked, str(existing["_id"]),
                    )
                    return _public_habit(existing, reminder)
                raise ToolError(
                    "This request_id is already used for a different habit."
                )
            document = copy.deepcopy(source)
            for key in ("_id", "revision", "mcp_request_id", "mcp_duplicate_of"):
                document.pop(key, None)
            document.update({
                "scope": "personal",
                "guild_id": None,
                "channel_id": None,
                "user_id": owner_key,
                "account_id": source.get("account_id") or account_id,
                "created": datetime.now().isoformat(),
                "completitions": [],
                "revision": 0,
                "mcp_request_id": request_id,
                "mcp_duplicate_of": source_id,
            })
            try:
                document["_id"] = storage_db.habits.insert_one(document).inserted_id
            except DuplicateKeyError:
                existing = storage_db.habits.find_one({
                    **_personal_query(owner_key),
                    "mcp_request_id": request_id,
                })
                if existing is not None and existing.get("mcp_duplicate_of") == source_id:
                    reminder = _reminder_for(
                        storage_db, linked, str(existing["_id"]),
                    )
                    return _public_habit(existing, reminder)
                raise ToolError(
                    "This request_id is already used for a different habit."
                ) from None
            if linked:
                try:
                    habit_jobs.duplicate_habit_tasks(
                        storage_db,
                        source_id,
                        str(document["_id"]),
                        account_id,
                    )
                except Exception:
                    storage_db.habits.delete_one({"_id": document["_id"]})
                    raise
            reminder = _reminder_for(storage_db, linked, str(document["_id"]))
            return _public_habit(document, reminder)
