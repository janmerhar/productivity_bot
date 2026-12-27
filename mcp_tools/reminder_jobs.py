import copy
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from threading import Lock
from typing import Any

from bson import ObjectId
from croniter import croniter
from fastmcp.exceptions import ToolError
from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from mcp_tools.standalone_schedule import merged_schedule, next_occurrence
from mcp_tools.time_utils import parse_time
from schemas.reminders import (
    BulkResumeResult,
    ChangedCount,
    DeletedReminder,
    Reminder,
    ReminderEmbed,
    ReminderMessageData,
    ReminderPage,
)
from schemas.schedules import CronSchedule, OneTimeSchedule2


_MENTION_TOKEN = re.compile(r"(?:<@!?\d+>|<@&\d+>|@everyone|@here)")
_MANAGED_MESSAGE_KEYS = {
    "message",
    "reminder_key",
    "embed",
    "expires_at",
    "notify_ping_users_in_dm",
}
_indexed_databases: set[tuple[int, str]] = set()
_index_lock = Lock()


def _ensure_indexes(db: Database) -> None:
    key = (id(db.client), db.name)
    if key in _indexed_databases:
        return
    with _index_lock:
        if key in _indexed_databases:
            return
        db.tasks.create_index(
            [("data.user_id", 1), ("mcp_request_id", 1)],
            unique=True,
            partialFilterExpression={"mcp_request_id": {"$exists": True}},
            name="tasks_mcp_reminder_request_unique",
        )
        _indexed_databases.add(key)


def _local_naive(value: datetime) -> datetime:
    return value.astimezone().replace(tzinfo=None)


def _stored_local_utc(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        value = value.astimezone()
    return value.astimezone(UTC)


def _utc_iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _doc_revision(doc: dict) -> int:
    value = doc.get("revision")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _revision_match(revision: int) -> dict:
    if revision == 0:
        return {"revision": {"$in": [0, None]}}
    return {"revision": revision}


def _user_filter(user_id: int) -> dict:
    return {
        "type": "message",
        "data.destination_type": "private",
        "data.user_id": user_id,
        "$or": [
            {"data.source": "reminder"},
            {"schedule.mode": "one-time"},
        ],
    }


def _is_reminder_doc(doc: dict) -> bool:
    data = doc.get("data") or {}
    if str(data.get("source") or "").strip().lower() == "reminder":
        return True
    schedule = doc.get("schedule") or {}
    return (
        isinstance(schedule, Mapping)
        and str(schedule.get("mode") or "").strip().lower() == "one-time"
        and doc.get("type") == "message"
    )


def _is_paused(doc: dict, now: datetime) -> bool:
    data = doc.get("data") or {}
    if not _as_bool(data.get("paused")):
        return False
    pause_until = _stored_local_utc(data.get("pause_until"))
    if pause_until is None:
        return True
    return (
        pause_until.replace(second=0, microsecond=0)
        > now.astimezone(UTC).replace(second=0, microsecond=0)
    )


def _owned_job(db: Database, user_id: int, reminder_id: str) -> dict:
    if not isinstance(reminder_id, str) or not ObjectId.is_valid(reminder_id):
        raise ToolError("Reminder not found.")
    doc = db.tasks.find_one({
        **_user_filter(user_id),
        "_id": ObjectId(reminder_id),
    })
    if doc is None or not _is_reminder_doc(doc):
        raise ToolError("Reminder not found.")
    return doc


def _revisioned_update(
    db: Database,
    doc: dict,
    user_id: int,
    changes: dict,
) -> dict:
    updated = db.tasks.find_one_and_update(
        {
            **_user_filter(user_id),
            "_id": doc["_id"],
            **_revision_match(_doc_revision(doc)),
        },
        {"$set": changes, "$inc": {"revision": 1}},
        return_document=ReturnDocument.AFTER,
    )
    if updated is None:
        raise ToolError("Reminder changed. Refresh and retry.")
    return updated


def _split_message_content(raw: str) -> tuple[str | None, str]:
    lines = [line.strip() for line in str(raw or "").splitlines()]
    mention_lines: list[str] = []
    body_lines: list[str] = []
    collecting_mentions = True
    for line in lines:
        if (
            collecting_mentions
            and line
            and all(_MENTION_TOKEN.fullmatch(token) for token in line.split())
        ):
            mention_lines.append(line)
            continue
        collecting_mentions = False
        body_lines.append(line)
    return (
        "\n".join(mention_lines).strip() or None,
        "\n".join(body_lines).strip(),
    )


def _content_values(doc: dict) -> dict:
    data = doc.get("data") or {}
    embed = data.get("embed")
    if not isinstance(embed, Mapping):
        embed = {}
    title = str(embed.get("title") or "").strip()
    description = str(embed.get("description") or "").strip()
    thumbnail_url = str(embed.get("thumbnail_url") or "").strip()
    ping_text, body_text = _split_message_content(data.get("message"))
    if not title:
        title = body_text.splitlines()[0].strip() if body_text else ""
    return {
        "title": title or "Untitled reminder",
        "description": description or None,
        "thumbnail_url": thumbnail_url or None,
        "ping_text": ping_text,
        "notify": _as_bool(data.get("notify_ping_users_in_dm")),
    }


def _build_data(
    user_id: int,
    title: str,
    description: str | None,
    *,
    ping_text: str | None,
    thumbnail_url: str | None,
    expires_at: str | None,
    notify: bool,
) -> dict:
    title = title.strip()
    if not title or "\n" in title or "\r" in title:
        raise ToolError("Provide a single-line title of 1 to 100 characters.")
    body = (description or "").strip() or None
    ping = (ping_text or "").strip()
    thumbnail = (thumbnail_url or "").strip() or None
    message_lines = []
    if ping:
        message_lines.append(ping)
    if not body and not thumbnail:
        message_lines.append(title)
    embed = None
    if body or thumbnail:
        embed = ReminderEmbed(
            title=title,
            description=body,
            thumbnail_url=thumbnail,
        ).model_dump(exclude_none=True)
    data = ReminderMessageData(
        message="\n".join(message_lines).strip(),
        reminder_key=" ".join(title.lower().split()),
        embed=embed,
        expires_at=expires_at,
        notify_ping_users_in_dm=True if notify else None,
    ).model_dump(exclude_none=True)
    data.update({
        "source": "reminder",
        "destination_type": "private",
        "user_id": user_id,
    })
    return data


def _rebuild_data(
    doc: dict,
    user_id: int,
    title: str,
    description: str | None,
    expires_at: str | None,
) -> dict:
    values = _content_values(doc)
    built = _build_data(
        user_id,
        title,
        description,
        ping_text=values["ping_text"],
        thumbnail_url=values["thumbnail_url"],
        expires_at=expires_at,
        notify=values["notify"],
    )
    existing = doc.get("data") or {}
    data = {
        key: value for key, value in existing.items()
        if key not in _MANAGED_MESSAGE_KEYS
    }
    data.update(built)
    return data


def _logical_schedule(doc: dict) -> dict:
    data = doc.get("data") or {}
    schedule = doc.get("schedule")
    if not isinstance(schedule, Mapping):
        schedule = {}
    expiry = _stored_local_utc(data.get("expires_at"))
    expires_at = _utc_iso(expiry) if expiry else None
    if str(schedule.get("mode") or "").strip().lower() == "cron":
        return {
            "cron": str(schedule.get("expression") or "").strip(),
            "timezone": str(schedule.get("timezone") or "").strip() or None,
            "expires_at": expires_at,
        }
    when = _stored_local_utc(schedule.get("datetime"))
    return {
        "remind_at": _utc_iso(when) if when else None,
        "expires_at": expires_at,
    }


def _task_schedule(schedule: dict) -> dict:
    if schedule.get("remind_at"):
        return OneTimeSchedule2(
            datetime=_local_naive(parse_time(schedule["remind_at"])).isoformat(),
        ).model_dump()
    return CronSchedule(
        expression=" ".join(str(schedule.get("cron") or "").split()),
        timezone=schedule.get("timezone"),
    ).model_dump()


def _local_expiry(schedule: dict) -> str | None:
    raw = schedule.get("expires_at")
    if not raw:
        return None
    return _local_naive(parse_time(raw)).isoformat()


def _next_after(schedule: dict, after: datetime) -> datetime | None:
    expiry = parse_time(schedule["expires_at"]) if schedule.get("expires_at") else None
    if schedule.get("remind_at"):
        candidate = parse_time(schedule["remind_at"])
        if candidate <= after or (expiry and candidate >= expiry):
            return None
        return candidate
    timezone = schedule.get("timezone")
    if timezone:
        return next_occurrence(schedule, after)
    try:
        iterator = croniter(
            schedule.get("cron") or "",
            after.astimezone().replace(tzinfo=None),
            max_years_between_matches=8,
        )
        wall_time = iterator.get_next(datetime)
    except (KeyError, ValueError):
        raise ToolError("No matching cron occurrence within eight years.") from None
    candidate = wall_time.astimezone().astimezone(UTC)
    return None if expiry and candidate >= expiry else candidate


def _safe_next_after(schedule: dict, after: datetime) -> datetime | None:
    try:
        return _next_after(schedule, after)
    except (ToolError, TypeError, ValueError):
        return None


def public_discord_reminder(doc: dict, now: datetime) -> Reminder:
    data = doc.get("data") or {}
    values = _content_values(doc)
    logical = _logical_schedule(doc)
    paused = _is_paused(doc, now)
    pause_until = _stored_local_utc(data.get("pause_until"))
    schedule = doc.get("schedule") if isinstance(doc.get("schedule"), Mapping) else {}
    if str(schedule.get("mode") or "").strip().lower() == "one-time":
        when = parse_time(logical["remind_at"]) if logical.get("remind_at") else None
        expiry = parse_time(logical["expires_at"]) if logical.get("expires_at") else None
        next_occurrence_value = None
        if (
            when is not None
            and doc.get("last_run") is None
            and (expiry is None or when < expiry)
        ):
            next_occurrence_value = _utc_iso(when)
    else:
        next_at = _safe_next_after(logical, now)
        next_occurrence_value = _utc_iso(next_at) if next_at else None
    return Reminder(
        id=str(doc["_id"]),
        revision=_doc_revision(doc),
        title=values["title"],
        description=values["description"],
        status="paused" if paused else "active",
        next_occurrence=next_occurrence_value,
        remind_at=logical.get("remind_at"),
        cron=logical.get("cron"),
        timezone=logical.get("timezone"),
        expires_at=logical.get("expires_at"),
        paused_until=(
            _utc_iso(pause_until)
            if _as_bool(data.get("paused")) and pause_until
            else None
        ),
    )


def _search_text(doc: dict, logical: dict) -> str:
    values = _content_values(doc)
    parts = [
        values["title"],
        values["description"] or "",
        logical.get("remind_at") or "",
        logical.get("cron") or "",
        logical.get("timezone") or "",
        logical.get("expires_at") or "",
        "Private",
        str(doc.get("_id") or ""),
    ]
    return " ".join(str(part) for part in parts).lower()


def get_discord_reminder(
    db: Database,
    user_id: int,
    reminder_id: str,
    now: datetime,
) -> Reminder:
    return public_discord_reminder(_owned_job(db, user_id, reminder_id), now)


def list_discord_reminders(
    db: Database,
    user_id: int,
    *,
    status: str,
    query: str | None,
    sort: str,
    limit: int,
    offset: int,
    now: datetime,
) -> ReminderPage:
    if status not in ("all", "active", "paused"):
        return ReminderPage(items=[], has_more=False)
    direction = -1 if sort == "descending" else 1
    search = (query or "").strip().lower()
    seen = 0
    page: list[Reminder] = []
    cursor = db.tasks.find(_user_filter(user_id)).sort("_id", direction)
    for doc in cursor:
        if not _is_reminder_doc(doc):
            continue
        paused = _is_paused(doc, now)
        if status == "active" and paused:
            continue
        if status == "paused" and not paused:
            continue
        if search and search not in _search_text(doc, _logical_schedule(doc)):
            continue
        if seen < offset:
            seen += 1
            continue
        page.append(public_discord_reminder(doc, now))
        seen += 1
        if len(page) > limit:
            break
    return ReminderPage(items=page[:limit], has_more=len(page) > limit)


def create_discord_reminder(
    db: Database,
    user_id: int,
    account: ObjectId,
    *,
    title: str,
    description: str | None,
    schedule: dict,
    request_id: str,
    now: datetime,
) -> Reminder:
    _ensure_indexes(db)
    task_schedule = _task_schedule(schedule)
    data = _build_data(
        user_id,
        title,
        description,
        ping_text=None,
        thumbnail_url=None,
        expires_at=_local_expiry(schedule),
        notify=False,
    )
    existing = db.tasks.find_one({
        "type": "message",
        "data.user_id": user_id,
        "mcp_request_id": request_id,
    })
    if existing is not None:
        if (
            existing.get("mcp_duplicate_of") is None
            and existing.get("data") == data
            and existing.get("schedule") == task_schedule
            and existing.get("account_id") == account
        ):
            return public_discord_reminder(existing, now)
        raise ToolError("This request_id is already used for a different reminder.")
    if _next_after(schedule, now) is None:
        raise ToolError("Choose a future reminder time before expiration.")
    document = {
        "guild_id": None,
        "channel_id": None,
        "type": "message",
        "data": data,
        "schedule": task_schedule,
        "last_run": None,
        "account_id": account,
        "revision": 0,
        "mcp_request_id": request_id,
    }
    try:
        inserted_id = db.tasks.insert_one(document).inserted_id
    except DuplicateKeyError:
        existing = db.tasks.find_one({
            "type": "message",
            "data.user_id": user_id,
            "mcp_request_id": request_id,
        })
        if (
            existing is not None
            and existing.get("mcp_duplicate_of") is None
            and existing.get("data") == data
            and existing.get("schedule") == task_schedule
            and existing.get("account_id") == account
        ):
            return public_discord_reminder(existing, now)
        raise ToolError("This request_id is already used for a different reminder.") from None
    document["_id"] = inserted_id
    return public_discord_reminder(document, now)


def update_discord_reminder(
    db: Database,
    user_id: int,
    reminder_id: str,
    *,
    title: str | None,
    description: str | None,
    remind_at: str | None,
    cron: str | None,
    timezone: str | None,
    expires_at: str | None,
    default_timezone: str | None,
    now: datetime,
) -> Reminder:
    doc = _owned_job(db, user_id, reminder_id)
    existing_data = dict(doc.get("data") or {})
    values = _content_values(doc)
    title_changed = title is not None
    description_changed = description is not None
    new_title = title.strip() if title_changed else values["title"]
    new_description = (
        (description or "").strip() or None
        if description_changed
        else values["description"]
    )
    if title_changed and (not new_title or "\n" in new_title or "\r" in new_title):
        raise ToolError("Provide a single-line title of 1 to 100 characters.")
    old_schedule = _logical_schedule(doc)
    new_schedule = old_schedule
    schedule_changed = any(
        value is not None
        for value in (remind_at, cron, timezone, expires_at)
    )
    if schedule_changed:
        effective_timezone = timezone
        if (
            remind_at is None
            and cron is not None
            and timezone is None
            and (old_schedule.get("cron") is None or not old_schedule.get("timezone"))
        ):
            effective_timezone = default_timezone
        new_schedule = merged_schedule(
            old_schedule,
            remind_at,
            cron,
            effective_timezone,
            expires_at,
        )
        if new_schedule != old_schedule and _next_after(new_schedule, now) is None:
            raise ToolError("Choose a future reminder time before expiration.")
    expiry_changed = (
        schedule_changed
        and new_schedule.get("expires_at") != old_schedule.get("expires_at")
    )
    changes: dict[str, Any] = {}
    if title_changed or description_changed or expiry_changed:
        expiry_local = (
            _local_expiry(new_schedule)
            if schedule_changed
            else existing_data.get("expires_at") or None
        )
        rebuilt = _rebuild_data(
            doc,
            user_id,
            new_title,
            new_description,
            expiry_local,
        )
        if rebuilt != existing_data:
            changes["data"] = rebuilt
    if schedule_changed and new_schedule != old_schedule:
        changes["schedule"] = _task_schedule(new_schedule)
    if not changes:
        return public_discord_reminder(doc, now)
    updated = _revisioned_update(db, doc, user_id, changes)
    return public_discord_reminder(updated, now)


def delete_discord_reminder(
    db: Database,
    user_id: int,
    reminder_id: str,
    *,
    revision: int,
    confirm: bool,
) -> DeletedReminder:
    doc = _owned_job(db, user_id, reminder_id)
    if not confirm:
        raise ToolError("Confirm permanent deletion of this specific reminder first.")
    current_revision = _doc_revision(doc)
    if revision != current_revision:
        raise ToolError("Reminder changed. Refresh and confirm deletion again.")
    result = db.tasks.delete_one({
        **_user_filter(user_id),
        "_id": doc["_id"],
        **_revision_match(current_revision),
    })
    if not result.deleted_count:
        raise ToolError("Reminder changed. Refresh and confirm deletion again.")
    return DeletedReminder(deleted_id=reminder_id)


def _pause_job(
    db: Database,
    doc: dict,
    user_id: int,
    until: datetime | None,
    now: datetime,
) -> dict:
    data = dict(doc.get("data") or {})
    currently_paused = _is_paused(doc, now)
    existing_until = _stored_local_utc(data.get("pause_until"))
    until_changed = until is not None and (
        existing_until is None
        or existing_until.replace(second=0, microsecond=0)
        != until.replace(second=0, microsecond=0)
    )
    if currently_paused and not until_changed:
        return doc
    data["paused"] = True
    if until is not None:
        data["pause_until"] = _local_naive(until).isoformat()
    elif not currently_paused:
        data.pop("pause_until", None)
    return _revisioned_update(db, doc, user_id, {"data": data})


def pause_discord_reminder(
    db: Database,
    user_id: int,
    reminder_id: str,
    *,
    until: str | None,
    now: datetime,
) -> Reminder:
    doc = _owned_job(db, user_id, reminder_id)
    until_time = parse_time(until) if until else None
    if until_time is not None and until_time <= now:
        raise ToolError("Choose a future pause end.")
    return public_discord_reminder(
        _pause_job(db, doc, user_id, until_time, now),
        now,
    )


def pause_all_discord_reminders(
    db: Database,
    user_id: int,
    *,
    until: str | None,
    now: datetime,
) -> ChangedCount:
    until_time = parse_time(until) if until else None
    if until_time is not None and until_time <= now:
        raise ToolError("Choose a future pause end.")
    changed = 0
    for doc in db.tasks.find(_user_filter(user_id)):
        if not _is_reminder_doc(doc) or _is_paused(doc, now):
            continue
        updated = _pause_job(db, doc, user_id, until_time, now)
        if updated is not doc:
            changed += 1
    return ChangedCount(changed_count=changed)


def resume_discord_reminder(
    db: Database,
    user_id: int,
    reminder_id: str,
    *,
    now: datetime,
) -> Reminder:
    doc = _owned_job(db, user_id, reminder_id)
    data = dict(doc.get("data") or {})
    had_pause_until = bool(str(data.get("pause_until") or "").strip())
    if not _is_paused(doc, now) and not had_pause_until:
        return public_discord_reminder(doc, now)
    data["paused"] = False
    data.pop("pause_until", None)
    updated = _revisioned_update(db, doc, user_id, {"data": data})
    return public_discord_reminder(updated, now)


def resume_all_discord_reminders(
    db: Database,
    user_id: int,
    *,
    now: datetime,
) -> BulkResumeResult:
    changed = skipped = 0
    for doc in db.tasks.find(_user_filter(user_id)):
        if not _is_reminder_doc(doc) or not _is_paused(doc, now):
            continue
        data = dict(doc.get("data") or {})
        data["paused"] = False
        data.pop("pause_until", None)
        try:
            _revisioned_update(db, doc, user_id, {"data": data})
        except ToolError:
            skipped += 1
            continue
        changed += 1
    return BulkResumeResult(changed_count=changed, skipped_count=skipped)


def duplicate_discord_reminder(
    db: Database,
    user_id: int,
    account: ObjectId,
    reminder_id: str,
    request_id: str,
    now: datetime,
) -> Reminder:
    source = _owned_job(db, user_id, reminder_id)
    _ensure_indexes(db)
    existing = db.tasks.find_one({
        "type": "message",
        "data.user_id": user_id,
        "mcp_request_id": request_id,
    })
    if existing is not None:
        if existing.get("mcp_duplicate_of") == str(source["_id"]):
            return public_discord_reminder(existing, now)
        raise ToolError("This request_id is already used for a different reminder.")
    document = {
        "guild_id": source.get("guild_id"),
        "channel_id": source.get("channel_id"),
        "type": source.get("type") or "message",
        "data": copy.deepcopy(source.get("data") or {}),
        "schedule": copy.deepcopy(source.get("schedule") or {}),
        "last_run": None,
        "account_id": source.get("account_id", account),
        "revision": 0,
        "mcp_request_id": request_id,
        "mcp_duplicate_of": str(source["_id"]),
    }
    try:
        inserted_id = db.tasks.insert_one(document).inserted_id
    except DuplicateKeyError:
        existing = db.tasks.find_one({
            "type": "message",
            "data.user_id": user_id,
            "mcp_request_id": request_id,
        })
        if existing is not None and existing.get("mcp_duplicate_of") == str(source["_id"]):
            return public_discord_reminder(existing, now)
        raise ToolError("This request_id is already used for a different reminder.") from None
    document["_id"] = inserted_id
    return public_discord_reminder(document, now)
