from __future__ import annotations

import asyncio
import html
import logging
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bson import ObjectId
from croniter import croniter
from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from schemas.reminders import ReminderSchedule
from services.reminder_schedule import (
    ReminderScheduleError,
    next_occurrence,
    parse_reminder_time,
    stored_utc,
)
from services.timezone_settings import normalize_timezone
from services.todo_service import get_personal
from slack_bot.notifications import (
    ACTION_OPEN_NOTIFICATION,
    notification_action_value,
)
from slack_bot.policy import (
    _all_members,
    _bot_user_id,
    can_share as _can_share_policy,
    load_policy,
)

logger = logging.getLogger(__name__)

REMINDER_KIND = "standalone_reminder"
TODO_KIND = "todo_due"
HABIT_KIND = "habit_prompt"
POMODORO_KIND = "pomodoro_completion"
ASSIGNMENT_KIND = "assignment"
SHARED_DUE_KIND = "shared_due"
PAGE_SIZE = 5
LEASE_SECONDS = 30
REQUEST_TIMEOUT_SECONDS = 10
RETRY_DELAYS = (5, 30, 120)
MAX_JOBS_PER_SCAN = 50
DOWNTIME_GRACE = timedelta(seconds=60)
UNKNOWN_DELIVERY_WARNING = (
    "Delivery outcome unknown. Check your Slack DMs before resending."
)
REMINDER_STATUS_FILTERS = ("all", "active", "paused", "finished")


class SlackReminderError(ValueError):
    """A reminder operation failed validation or its record changed."""


def current_utc() -> datetime:
    return datetime.now(UTC)


def normalize_reminder_status_filter(value: object) -> str:
    if isinstance(value, str) and value in REMINDER_STATUS_FILTERS:
        return value
    return "all"


def occurrence_key(value: datetime) -> str:
    when = stored_utc(value)
    if when is None:
        raise SlackReminderError("Use a valid UTC schedule time.")
    return when.replace(microsecond=when.microsecond // 1000 * 1000).isoformat()


def _normalize_title(value: object) -> str:
    title = value.strip() if isinstance(value, str) else ""
    if not title or len(title) > 100 or "\n" in title or "\r" in title:
        raise SlackReminderError(
            "Use a single-line reminder title of 1 to 100 characters."
        )
    return title


def normalize_schedule(schedule: dict) -> dict:
    try:
        parsed = ReminderSchedule.from_document(schedule)
    except ValueError as exc:
        raise SlackReminderError(str(exc)) from None
    if parsed.remind_at is not None:
        remind_at = parse_reminder_time(parsed.remind_at)
        normalized: dict[str, Any] = {"remind_at": remind_at.isoformat()}
    else:
        cron = " ".join((parsed.cron or "").split())
        if len(cron.split()) != 5 or not croniter.is_valid(cron):
            raise SlackReminderError(
                "Provide a five-field cron expression and IANA timezone."
            )
        try:
            ZoneInfo(parsed.timezone or "")
        except (ValueError, ZoneInfoNotFoundError):
            raise SlackReminderError("Use a valid IANA timezone.") from None
        normalized = {"cron": cron, "timezone": parsed.timezone}
    if parsed.expires_at is not None:
        normalized["expires_at"] = parse_reminder_time(
            parsed.expires_at
        ).isoformat()
    return normalized


def ensure_delivery_indexes(db: Database) -> None:
    db.slack_jobs.create_index(
        [("status", 1), ("next_attempt_at", 1)],
        name="slack_jobs_due",
    )
    db.slack_jobs.create_index(
        [("team", 1), ("kind", 1), ("request_id", 1)],
        unique=True,
        partialFilterExpression={
            "kind": REMINDER_KIND,
            "request_id": {"$type": "string"},
        },
        name="slack_jobs_request_unique",
    )
    db.slack_jobs.create_index(
        [
            ("team", 1),
            ("kind", 1),
            ("source_id", 1),
            ("occurrence_key", 1),
            ("recipient", 1),
        ],
        unique=True,
        partialFilterExpression={"occurrence_key": {"$type": "string"}},
        name="slack_jobs_occurrence_unique",
    )
    db.slack_jobs.create_index(
        [("team", 1), ("account_id", 1), ("kind", 1), ("created_at", -1)],
        name="slack_jobs_owner_list",
    )


def _reminder_query(
    team: str,
    account: ObjectId,
    recipient: str,
) -> dict:
    return {
        "team": team,
        "kind": REMINDER_KIND,
        "account_id": account,
        "recipient": recipient,
    }


def create_standalone_reminder(
    db: Database,
    *,
    team: str,
    account: ObjectId,
    recipient: str,
    request_id: str,
    title: str,
    schedule: dict,
    timezone: str,
    now: datetime | None = None,
) -> dict:
    if (
        not isinstance(request_id, str)
        or not request_id.startswith("slack:")
        or len(request_id) > 200
    ):
        raise SlackReminderError("The reminder request could not be identified.")
    title = _normalize_title(title)
    zone = normalize_timezone(timezone)
    if zone is None:
        raise SlackReminderError("Set your timezone before creating a reminder.")
    normalized = normalize_schedule(schedule)
    stamp = stored_utc(now) or current_utc()
    existing = db.slack_jobs.find_one(
        {
            "team": team,
            "kind": REMINDER_KIND,
            "request_id": request_id,
        }
    )
    if existing is not None:
        return existing
    try:
        when = next_occurrence(normalized, stamp)
    except ReminderScheduleError as exc:
        raise SlackReminderError(str(exc)) from None
    if when is None:
        raise SlackReminderError("Choose a future reminder time before expiry.")
    key = occurrence_key(when)
    document = {
        "_id": ObjectId(),
        "kind": REMINDER_KIND,
        "team": team,
        "account_id": account,
        "recipient": recipient,
        "request_id": request_id,
        "title": title,
        "schedule": normalized,
        "timezone": zone,
        "revision": 0,
        "status": "active",
        "occurrence_key": key,
        "scheduled_at": when,
        "next_attempt_at": when,
        "attempts": 0,
        "paused_until": None,
        "claim_token": None,
        "lease_until": None,
        "dispatch_state": None,
        "last_error": None,
        "channel_id": None,
        "message_ts": None,
        "created_at": stamp,
        "updated_at": stamp,
    }
    document["source_id"] = document["_id"]
    try:
        db.slack_jobs.insert_one(document)
        return document
    except DuplicateKeyError:
        replay = db.slack_jobs.find_one(
            {
                "team": team,
                "kind": REMINDER_KIND,
                "request_id": request_id,
            }
        )
        if replay is not None:
            return replay
        raise SlackReminderError(
            "A reminder with this occurrence already exists."
        ) from None


def _owned_reminder(
    db: Database,
    team: str,
    account: ObjectId,
    recipient: str,
    reminder_id: str,
    revision: int | None = None,
) -> dict | None:
    if not ObjectId.is_valid(reminder_id):
        return None
    query = {
        **_reminder_query(team, account, recipient),
        "_id": ObjectId(reminder_id),
    }
    item = db.slack_jobs.find_one(query)
    if item is None:
        return None
    if revision is not None and item.get("revision", 0) != revision:
        return None
    return item


def get_standalone_reminder(
    db: Database,
    team: str,
    account: ObjectId,
    recipient: str,
    reminder_id: str,
    revision: int | None = None,
) -> dict | None:
    return _owned_reminder(
        db, team, account, recipient, reminder_id, revision=revision
    )


def list_standalone_reminders(
    db: Database,
    team: str,
    account: ObjectId,
    recipient: str,
    page: int = 0,
    *,
    status_filter: str = "all",
) -> tuple[list[dict], int, bool]:
    current = page if type(page) is int and page >= 0 else 0
    query = _reminder_query(team, account, recipient)
    selected_filter = normalize_reminder_status_filter(status_filter)
    if selected_filter == "active":
        query["status"] = {"$in": ["active", "leased"]}
    elif selected_filter == "paused":
        query["status"] = "paused"
    elif selected_filter == "finished":
        query["status"] = {"$in": ["delivered", "expired", "cancelled"]}
    rows = list(
        db.slack_jobs.find(query)
        .sort([("created_at", -1), ("_id", -1)])
        .skip(current * PAGE_SIZE)
        .limit(PAGE_SIZE + 1)
    )
    if not rows and current > 0:
        current = 0
        rows = list(
            db.slack_jobs.find(query)
            .sort([("created_at", -1), ("_id", -1)])
            .limit(PAGE_SIZE + 1)
        )
    return rows[:PAGE_SIZE], current, len(rows) > PAGE_SIZE


def update_standalone_reminder(
    db: Database,
    *,
    team: str,
    account: ObjectId,
    recipient: str,
    reminder_id: str,
    revision: int,
    title: str,
    schedule: dict,
    timezone: str,
    now: datetime | None = None,
) -> dict:
    title = _normalize_title(title)
    zone = normalize_timezone(timezone)
    if zone is None:
        raise SlackReminderError("Set your timezone before editing a reminder.")
    normalized = normalize_schedule(schedule)
    stamp = stored_utc(now) or current_utc()
    current = _owned_reminder(
        db, team, account, recipient, reminder_id, revision=revision
    )
    if current is None or current.get("status") not in (
        "active",
        "paused",
        "leased",
    ):
        raise SlackReminderError(
            "Reminder changed or is unavailable. Refresh and try again."
        )
    schedule_changed = (
        normalized != current.get("schedule") or zone != current.get("timezone")
    )
    when = stored_utc(current.get("scheduled_at"))
    if schedule_changed or when is None or when <= stamp:
        try:
            when = next_occurrence(normalized, stamp)
        except ReminderScheduleError as exc:
            raise SlackReminderError(str(exc)) from None
    if when is None:
        raise SlackReminderError("Choose a future reminder time before expiry.")
    paused = current.get("status") == "paused"
    paused_until = stored_utc(current.get("paused_until")) if paused else None
    updates = {
        "title": title,
        "schedule": normalized,
        "timezone": zone,
        "scheduled_at": when,
        "occurrence_key": occurrence_key(when),
        "next_attempt_at": paused_until or when,
        "paused_until": paused_until,
        "status": "paused" if paused else "active",
        "claim_token": None,
        "lease_until": None,
        "dispatch_state": None,
        "attempts": 0 if schedule_changed else current.get("attempts", 0),
        "last_error": None,
        "updated_at": stamp,
    }
    updated = db.slack_jobs.find_one_and_update(
        {
            **_reminder_query(team, account, recipient),
            "_id": current["_id"],
            "revision": revision,
            "status": current["status"],
        },
        {"$set": updates, "$inc": {"revision": 1}},
        return_document=ReturnDocument.AFTER,
    )
    if updated is None:
        raise SlackReminderError(
            "Reminder changed or is unavailable. Refresh and try again."
        )
    return updated


def pause_standalone_reminder(
    db: Database,
    *,
    team: str,
    account: ObjectId,
    recipient: str,
    reminder_id: str,
    revision: int,
    until: datetime | None = None,
    now: datetime | None = None,
) -> dict:
    stamp = stored_utc(now) or current_utc()
    pause_until = stored_utc(until)
    if pause_until is not None and pause_until <= stamp:
        raise SlackReminderError("Choose a future pause end.")
    current = _owned_reminder(
        db, team, account, recipient, reminder_id, revision=revision
    )
    if current is None:
        raise SlackReminderError(
            "Reminder changed or is unavailable. Refresh and try again."
        )
    if current.get("status") == "paused" and stored_utc(
        current.get("paused_until")
    ) == pause_until:
        return current
    if current.get("status") not in ("active", "paused", "leased"):
        raise SlackReminderError("Only active or paused reminders can be paused.")
    scheduled = stored_utc(current.get("scheduled_at")) or stamp
    updated = db.slack_jobs.find_one_and_update(
        {
            **_reminder_query(team, account, recipient),
            "_id": current["_id"],
            "revision": revision,
            "status": current["status"],
        },
        {
            "$set": {
                "status": "paused",
                "paused_until": pause_until,
                "next_attempt_at": pause_until or scheduled,
                "claim_token": None,
                "lease_until": None,
                "dispatch_state": None,
                "updated_at": stamp,
            },
            "$inc": {"revision": 1},
        },
        return_document=ReturnDocument.AFTER,
    )
    if updated is None:
        raise SlackReminderError(
            "Reminder changed or is unavailable. Refresh and try again."
        )
    return updated


def _resumed_state(item: dict, stamp: datetime) -> dict:
    schedule = item["schedule"]
    paused_until = stored_utc(item.get("paused_until"))
    cutoff = paused_until if paused_until and paused_until <= stamp else stamp
    try:
        when = next_occurrence(schedule, cutoff)
        if (
            schedule.get("cron")
            and when is not None
            and when < stamp - DOWNTIME_GRACE
        ):
            when = next_occurrence(schedule, stamp)
    except ReminderScheduleError:
        when = None
    if when is None:
        return {
            "status": "expired",
            "paused_until": None,
            "next_attempt_at": None,
            "claim_token": None,
            "lease_until": None,
            "dispatch_state": None,
            "updated_at": stamp,
        }
    return {
        "status": "active",
        "paused_until": None,
        "occurrence_key": occurrence_key(when),
        "scheduled_at": when,
        "next_attempt_at": when,
        "attempts": 0,
        "last_error": None,
        "claim_token": None,
        "lease_until": None,
        "dispatch_state": None,
        "updated_at": stamp,
    }


def resume_standalone_reminder(
    db: Database,
    *,
    team: str,
    account: ObjectId,
    recipient: str,
    reminder_id: str,
    revision: int,
    now: datetime | None = None,
) -> dict:
    stamp = stored_utc(now) or current_utc()
    current = _owned_reminder(
        db, team, account, recipient, reminder_id, revision=revision
    )
    if current is None:
        raise SlackReminderError(
            "Reminder changed or is unavailable. Refresh and try again."
        )
    if current.get("status") == "active":
        return current
    if current.get("status") != "paused":
        raise SlackReminderError("Only paused reminders can be resumed.")
    updated = db.slack_jobs.find_one_and_update(
        {
            **_reminder_query(team, account, recipient),
            "_id": current["_id"],
            "revision": revision,
            "status": "paused",
        },
        {"$set": _resumed_state(current, stamp), "$inc": {"revision": 1}},
        return_document=ReturnDocument.AFTER,
    )
    if updated is None:
        raise SlackReminderError(
            "Reminder changed or is unavailable. Refresh and try again."
        )
    return updated


def duplicate_standalone_reminder(
    db: Database,
    *,
    team: str,
    account: ObjectId,
    recipient: str,
    reminder_id: str,
    revision: int,
    now: datetime | None = None,
) -> dict:
    current = _owned_reminder(
        db, team, account, recipient, reminder_id, revision=revision
    )
    if current is None:
        raise SlackReminderError(
            "Reminder changed or is unavailable. Refresh and try again."
        )
    return create_standalone_reminder(
        db,
        team=team,
        account=account,
        recipient=recipient,
        request_id=f"slack:duplicate:{uuid4().hex}",
        title=current["title"],
        schedule=current["schedule"],
        timezone=current["timezone"],
        now=now,
    )


def delete_standalone_reminder(
    db: Database,
    *,
    team: str,
    account: ObjectId,
    recipient: str,
    reminder_id: str,
    revision: int,
) -> bool:
    if not ObjectId.is_valid(reminder_id):
        raise SlackReminderError(
            "Reminder changed or is unavailable. Refresh and try again."
        )
    result = db.slack_jobs.delete_one(
        {
            **_reminder_query(team, account, recipient),
            "_id": ObjectId(reminder_id),
            "revision": revision,
        }
    )
    if not result.deleted_count:
        raise SlackReminderError(
            "Reminder changed or is unavailable. Refresh and try again."
        )
    return True


def _valid_todo_alert(todo: dict) -> tuple[dict, datetime] | None:
    alert = todo.get("slack_due_alert")
    due = stored_utc(todo.get("due_at"))
    if (
        not isinstance(alert, dict)
        or alert.get("enabled") is not True
        or not isinstance(alert.get("team"), str)
        or not alert.get("team")
        or not isinstance(alert.get("recipient"), str)
        or not alert.get("recipient")
        or due is None
        or stored_utc(alert.get("due_at")) != due
        or todo.get("due_date") is not None
        or todo.get("status") == "done"
        or not isinstance(todo.get("_id"), ObjectId)
        or not isinstance(todo.get("account_id"), ObjectId)
    ):
        return None
    return alert, due


def cancel_todo_jobs(
    db: Database,
    *,
    todo_ids: list[ObjectId] | None = None,
    account_id: ObjectId | None = None,
    now: datetime | None = None,
) -> None:
    query: dict[str, Any] = {
        "kind": TODO_KIND,
        "status": {"$in": ["active", "paused"]},
    }
    if todo_ids is not None:
        query["source_id"] = {"$in": todo_ids}
    if account_id is not None:
        query["account_id"] = account_id
    if todo_ids == [] or (todo_ids is None and account_id is None):
        return
    stamp = stored_utc(now) or current_utc()
    db.slack_jobs.update_many(
        query,
        {
            "$set": {
                "status": "cancelled",
                "next_attempt_at": None,
                "claim_token": None,
                "lease_until": None,
                "dispatch_state": None,
                "updated_at": stamp,
            }
        },
    )


def todo_ids_in_list(db: Database, list_id: str) -> list[ObjectId]:
    if not ObjectId.is_valid(list_id):
        return []
    return [
        row["_id"]
        for row in db.todos.find(
            {"list_id": ObjectId(list_id)},
            {"_id": 1},
        )
    ]


def sync_todo_job(
    db: Database,
    todo: dict,
    *,
    now: datetime | None = None,
) -> dict | None:
    todo_id = todo.get("_id")
    account = todo.get("account_id")
    if not isinstance(todo_id, ObjectId):
        return None
    valid = _valid_todo_alert(todo)
    row = (
        get_personal(db, account, str(todo_id))
        if isinstance(account, ObjectId)
        else None
    )
    if (
        valid is None
        or row is None
        or row[1].get("scope") != "personal"
        or row[1].get("user_id") != account
    ):
        cancel_todo_jobs(db, todo_ids=[todo_id], now=now)
        return None
    alert, due = valid
    stamp = stored_utc(now) or current_utc()
    key = occurrence_key(due)
    db.slack_jobs.update_many(
        {
            "kind": TODO_KIND,
            "source_id": todo_id,
            "status": {"$in": ["active", "paused"]},
            "occurrence_key": {"$ne": key},
        },
        {
            "$set": {
                "status": "cancelled",
                "next_attempt_at": None,
                "claim_token": None,
                "lease_until": None,
                "dispatch_state": None,
                "updated_at": stamp,
            }
        },
    )
    identity = {
        "team": alert["team"],
        "kind": TODO_KIND,
        "source_id": todo_id,
        "occurrence_key": key,
        "recipient": alert["recipient"],
    }
    existing = db.slack_jobs.find_one(identity)
    if existing is not None:
        if existing.get("status") == "active":
            db.slack_jobs.update_one(
                {
                    "_id": existing["_id"],
                    "status": "active",
                    "claim_token": None,
                },
                {
                    "$set": {
                        "account_id": account,
                        "revision": todo.get("revision", 0),
                        "scheduled_at": due,
                        "updated_at": stamp,
                    }
                },
            )
            existing = db.slack_jobs.find_one({"_id": existing["_id"]}) or existing
        elif existing.get("status") == "cancelled":
            db.slack_jobs.update_one(
                {"_id": existing["_id"], "status": "cancelled"},
                {
                    "$set": {
                        "account_id": account,
                        "revision": todo.get("revision", 0),
                        "scheduled_at": due,
                        "next_attempt_at": due,
                        "attempts": 0,
                        "status": "active",
                        "claim_token": None,
                        "lease_until": None,
                        "dispatch_state": None,
                        "last_error": None,
                        "updated_at": stamp,
                    }
                },
            )
            existing = db.slack_jobs.find_one({"_id": existing["_id"]}) or existing
        return existing
    document = {
        "_id": ObjectId(),
        "kind": TODO_KIND,
        "team": alert["team"],
        "account_id": account,
        "recipient": alert["recipient"],
        "source_id": todo_id,
        "revision": todo.get("revision", 0),
        "occurrence_key": key,
        "scheduled_at": due,
        "next_attempt_at": due,
        "status": "active",
        "attempts": 0,
        "claim_token": None,
        "lease_until": None,
        "dispatch_state": None,
        "last_error": None,
        "channel_id": None,
        "message_ts": None,
        "created_at": stamp,
        "updated_at": stamp,
    }
    try:
        db.slack_jobs.insert_one(document)
        return document
    except DuplicateKeyError:
        return db.slack_jobs.find_one(identity)


def sync_todo_job_from_db(
    db: Database,
    account: ObjectId,
    todo_id: str,
    *,
    now: datetime | None = None,
) -> dict | None:
    if not ObjectId.is_valid(todo_id):
        return None
    row = get_personal(db, account, todo_id)
    if row is None:
        cancel_todo_jobs(db, todo_ids=[ObjectId(todo_id)], now=now)
        return None
    return sync_todo_job(db, row[0], now=now)


def repair_todo_jobs(db: Database, *, now: datetime | None = None) -> None:
    valid: dict[tuple[ObjectId, str], str] = {}
    for todo in db.todos.find(
        {"$and": [{"slack_due_alert.enabled": True}, {"status": {"$ne": "done"}}]},
        {
            "_id": 1,
            "account_id": 1,
            "due_at": 1,
            "due_date": 1,
            "status": 1,
            "slack_due_alert": 1,
            "revision": 1,
            "list_id": 1,
        },
    ):
        job = sync_todo_job(db, todo, now=now)
        if job is not None and isinstance(todo.get("account_id"), ObjectId):
            valid[(todo["account_id"], str(todo["_id"]))] = job["occurrence_key"]
    for job in db.slack_jobs.find(
        {
            "kind": TODO_KIND,
            "status": {"$in": ["active", "paused"]},
        },
        {"_id": 1, "account_id": 1, "source_id": 1, "occurrence_key": 1},
    ):
        key = (job.get("account_id"), str(job.get("source_id")))
        if valid.get(key) != job.get("occurrence_key"):
            cancel_todo_jobs(db, todo_ids=[job.get("source_id")], now=now)


def _habit_cron(reminder_time: str) -> dict:
    hour, minute = (int(part) for part in reminder_time.split(":"))
    return {"cron": f"{minute} {hour} * * *"}


def cancel_habit_jobs(
    db: Database,
    habit_id: str,
    *,
    now: datetime | None = None,
) -> None:
    stamp = stored_utc(now) or current_utc()
    db.slack_jobs.update_many(
        {
            "kind": HABIT_KIND,
            "source_id": str(habit_id),
            "status": {"$in": ["active", "paused", "leased"]},
        },
        {
            "$set": {
                "status": "cancelled",
                "next_attempt_at": None,
                "claim_token": None,
                "lease_until": None,
                "dispatch_state": None,
                "updated_at": stamp,
            }
        },
    )


def _habit_next(
    reminder_time: str,
    zone_name: str,
    after: datetime,
) -> datetime | None:
    schedule = {
        **_habit_cron(reminder_time),
        "timezone": zone_name,
    }
    try:
        return next_occurrence(schedule, after)
    except ReminderScheduleError:
        return None


def _habit_local_date(value: datetime, zone_name: str) -> str:
    return value.astimezone(ZoneInfo(zone_name)).date().isoformat()


def sync_habit_jobs(
    db: Database,
    *,
    team: str,
    account: ObjectId,
    recipient: str,
    habit: dict,
    now: datetime | None = None,
    suppress_today: bool = False,
) -> dict | None:
    from slack_bot import habits as slack_habits

    stamp = stored_utc(now) or current_utc()
    habit_id = str(habit.get("_id") or "")
    if not ObjectId.is_valid(habit_id):
        return None
    current = db.habits.find_one(
        {
            "_id": ObjectId(habit_id),
            "scope": "personal",
            "user_id": account,
            "account_id": account,
        }
    )
    zone_name = slack_habits.saved_timezone(db, account)
    reminder_time = (
        current.get("reminder_time") if isinstance(current, dict) else None
    )
    normalized = None
    if isinstance(reminder_time, str) and reminder_time and zone_name:
        try:
            normalized = slack_habits.parse_reminder_time(reminder_time)
        except ValueError:
            normalized = None
    base = {
        "kind": HABIT_KIND,
        "team": team,
        "source_id": habit_id,
        "recipient": recipient,
    }
    if current is None or normalized is None or zone_name is None:
        cancel_habit_jobs(db, habit_id, now=stamp)
        return None
    after = stamp
    if suppress_today:
        zone = ZoneInfo(zone_name)
        local_today = stamp.astimezone(zone).date()
        after = datetime.combine(
            local_today + timedelta(days=1),
            datetime.min.time(),
            tzinfo=zone,
        ).astimezone(UTC)
    future = _habit_next(normalized, zone_name, after)
    if future is None:
        cancel_habit_jobs(db, habit_id, now=stamp)
        return None
    occurrence = _habit_local_date(future, zone_name)
    identity = {**base, "occurrence_key": occurrence}
    db.slack_jobs.update_many(
        {
            **base,
            "status": {"$in": ["active", "paused", "leased"]},
            "occurrence_key": {"$ne": occurrence},
        },
        {
            "$set": {
                "status": "cancelled",
                "next_attempt_at": None,
                "claim_token": None,
                "lease_until": None,
                "dispatch_state": None,
                "updated_at": stamp,
            }
        },
    )
    fields = {
        "team": team,
        "kind": HABIT_KIND,
        "account_id": account,
        "recipient": recipient,
        "source_id": habit_id,
        "occurrence_key": occurrence,
        "scheduled_at": future,
        "next_attempt_at": future,
        "reminder_time": normalized,
        "timezone": zone_name,
        "revision": current.get("revision", 0),
        "updated_at": stamp,
    }
    existing = db.slack_jobs.find_one(identity)
    if existing is None:
        document = {
            "_id": ObjectId(),
            **fields,
            "title": str(current.get("name") or "Habit"),
            "status": "active",
            "attempts": 0,
            "claim_token": None,
            "lease_until": None,
            "dispatch_state": None,
            "last_error": None,
            "channel_id": None,
            "message_ts": None,
            "created_at": stamp,
        }
        try:
            db.slack_jobs.insert_one(document)
            return document
        except DuplicateKeyError:
            return db.slack_jobs.find_one(identity)
    if (
        existing.get("status") in ("active", "leased")
        and stored_utc(existing.get("scheduled_at")) == future
        and existing.get("reminder_time") == normalized
        and existing.get("timezone") == zone_name
    ):
        return existing
    updated = db.slack_jobs.find_one_and_update(
        {"_id": existing["_id"]},
        {
            "$set": {
                **fields,
                "title": str(current.get("name") or "Habit"),
                "status": "active",
                "attempts": 0,
                "claim_token": None,
                "lease_until": None,
                "dispatch_state": None,
                "last_error": None,
                "channel_id": None,
                "message_ts": None,
            }
        },
        return_document=ReturnDocument.AFTER,
    )
    return updated


def repair_habit_jobs(db: Database, *, now: datetime | None = None) -> None:
    from slack_bot import habits as slack_habits

    stamp = stored_utc(now) or current_utc()
    for job in db.slack_jobs.find(
        {
            "kind": HABIT_KIND,
            "status": {"$in": ["active", "paused", "leased"]},
        }
    ):
        account = job.get("account_id")
        habit_id = str(job.get("source_id") or "")
        current = None
        if isinstance(account, ObjectId) and ObjectId.is_valid(habit_id):
            current = db.habits.find_one(
                {
                    "_id": ObjectId(habit_id),
                    "scope": "personal",
                    "user_id": account,
                    "account_id": account,
                }
            )
        zone_name = (
            slack_habits.saved_timezone(db, account)
            if isinstance(account, ObjectId)
            else None
        )
        team = str(job.get("team") or "")
        recipient = str(job.get("recipient") or "")
        valid = (
            current is not None
            and zone_name is not None
            and job.get("timezone") == zone_name
            and _identity_matches(db, team, recipient, account)
            and current.get("reminder_time") == job.get("reminder_time")
        )
        if not valid:
            cancel_habit_jobs(db, habit_id, now=stamp)
            continue
        if job.get("status") == "active":
            scheduled = stored_utc(job.get("scheduled_at"))
            if scheduled is None or job.get("occurrence_key") != _habit_local_date(
                scheduled, zone_name
            ):
                sync_habit_jobs(
                    db,
                    team=team,
                    account=account,
                    recipient=recipient,
                    habit=current,
                    now=stamp,
                )
    for habit in db.habits.find(
        {
            "scope": "personal",
            "reminder_time": {"$type": "string", "$nin": [""]},
            "slack_team": {"$type": "string", "$ne": ""},
            "slack_recipient": {"$type": "string", "$ne": ""},
        }
    ):
        account = habit.get("account_id")
        if not isinstance(account, ObjectId):
            continue
        team = habit.get("slack_team")
        recipient = habit.get("slack_recipient")
        if not _identity_matches(db, team, recipient, account):
            continue
        current_jobs = list(
            db.slack_jobs.find(
                {
                    "kind": HABIT_KIND,
                    "team": team,
                    "source_id": str(habit["_id"]),
                    "recipient": recipient,
                    "status": {"$in": ["active", "leased"]},
                },
                {"_id": 1},
            )
        )
        if not current_jobs:
            sync_habit_jobs(
                db,
                team=team,
                account=account,
                recipient=recipient,
                habit=habit,
                now=stamp,
            )


def cancel_pomodoro_jobs(
    db: Database,
    *,
    team: str,
    account: ObjectId,
    occurrence_key: str | None = None,
    now: datetime | None = None,
) -> None:
    stamp = stored_utc(now) or current_utc()
    query: dict[str, Any] = {
        "kind": POMODORO_KIND,
        "team": team,
        "account_id": account,
        "status": {"$in": ["active", "paused", "leased"]},
    }
    if occurrence_key is not None:
        query["occurrence_key"] = occurrence_key
    db.slack_jobs.update_many(
        query,
        {
            "$set": {
                "status": "cancelled",
                "next_attempt_at": None,
                "claim_token": None,
                "lease_until": None,
                "dispatch_state": None,
                "updated_at": stamp,
            }
        },
    )


def sync_pomodoro_job(
    db: Database,
    timer: dict,
    *,
    now: datetime | None = None,
) -> dict | None:
    if not isinstance(timer, dict) or timer.get("state") != "running":
        return None
    end = stored_utc(timer.get("end_at"))
    team = timer.get("team")
    account = timer.get("account_id")
    recipient = timer.get("recipient")
    session_id = timer.get("session_id")
    phase_id = timer.get("phase_id")
    if (
        end is None
        or not isinstance(team, str)
        or not team
        or not isinstance(account, ObjectId)
        or not isinstance(recipient, str)
        or not recipient
        or not isinstance(session_id, str)
        or not session_id
        or not isinstance(phase_id, str)
        or not phase_id
    ):
        return None
    stamp = stored_utc(now) or current_utc()
    occurrence = f"{session_id}:{phase_id}"
    identity = {
        "team": team,
        "kind": POMODORO_KIND,
        "source_id": session_id,
        "occurrence_key": occurrence,
        "recipient": recipient,
    }
    fields = {
        **identity,
        "account_id": account,
        "session_id": session_id,
        "phase_id": phase_id,
        "scheduled_at": end,
        "next_attempt_at": end,
        "revision": int(timer.get("revision") or 0),
        "updated_at": stamp,
    }
    existing = db.slack_jobs.find_one(identity)
    if existing is None:
        document = {
            "_id": ObjectId(),
            **fields,
            "status": "active",
            "attempts": 0,
            "claim_token": None,
            "lease_until": None,
            "dispatch_state": None,
            "last_error": None,
            "channel_id": None,
            "message_ts": None,
            "created_at": stamp,
        }
        try:
            db.slack_jobs.insert_one(document)
            return document
        except DuplicateKeyError:
            return db.slack_jobs.find_one(identity)
    if (
        existing.get("status") in ("active", "leased")
        and stored_utc(existing.get("scheduled_at")) == end
        and existing.get("revision") == fields["revision"]
    ):
        return existing
    return db.slack_jobs.find_one_and_update(
        {"_id": existing["_id"]},
        {
            "$set": {
                **fields,
                "status": "active",
                "attempts": 0,
                "claim_token": None,
                "lease_until": None,
                "dispatch_state": None,
                "last_error": None,
                "channel_id": None,
                "message_ts": None,
            }
        },
        return_document=ReturnDocument.AFTER,
    )


def repair_pomodoro_jobs(db: Database, *, now: datetime | None = None) -> None:
    stamp = stored_utc(now) or current_utc()
    for timer in db.slack_pomodoros.find({"state": "running"}):
        session_id = timer.get("session_id")
        phase_id = timer.get("phase_id")
        end = stored_utc(timer.get("end_at"))
        if not isinstance(session_id, str) or not isinstance(phase_id, str) or end is None:
            continue
        occurrence = f"{session_id}:{phase_id}"
        current = db.slack_jobs.find_one(
            {
                "kind": POMODORO_KIND,
                "team": timer.get("team"),
                "account_id": timer.get("account_id"),
                "occurrence_key": occurrence,
                "status": {"$in": ["active", "leased"]},
            }
        )
        if (
            current is None
            or stored_utc(current.get("scheduled_at")) != end
            or (
                current.get("status") == "active"
                and current.get("revision") != timer.get("revision")
            )
        ):
            sync_pomodoro_job(db, timer, now=stamp)
    for job in db.slack_jobs.find(
        {
            "kind": POMODORO_KIND,
            "status": {"$in": ["active", "paused", "leased"]},
        }
    ):
        timer = db.slack_pomodoros.find_one(
            {
                "team": job.get("team"),
                "account_id": job.get("account_id"),
            }
        )
        completed_match = (
            isinstance(timer, dict)
            and _completed_phase(
                timer,
                job.get("session_id"),
                job.get("phase_id"),
            )
            is not None
        )
        current_match = (
            isinstance(timer, dict)
            and timer.get("state") == "running"
            and timer.get("session_id") == job.get("session_id")
            and timer.get("phase_id") == job.get("phase_id")
            and stored_utc(timer.get("end_at"))
            == stored_utc(job.get("scheduled_at"))
        )
        if timer is None or not (completed_match or current_match):
            db.slack_jobs.update_one(
                {
                    "_id": job["_id"],
                    "status": job.get("status"),
                    "claim_token": job.get("claim_token"),
                },
                {
                    "$set": {
                        "status": "cancelled",
                        "next_attempt_at": None,
                        "claim_token": None,
                        "lease_until": None,
                        "dispatch_state": None,
                        "updated_at": stamp,
                    }
                },
            )


def _identity_matches(
    db: Database,
    team: str,
    recipient: str,
    account: ObjectId,
) -> bool:
    identity = db.identities.find_one(
        {
            "_id": {"issuer": "slack", "subject": f"{team}:{recipient}"},
            "account_id": account,
        },
        {"_id": 1},
    )
    return identity is not None


def _claim_filter(job: dict) -> dict:
    return {
        "_id": job["_id"],
        "status": "leased",
        "claim_token": job["claim_token"],
        "revision": job["revision"],
        "occurrence_key": job["occurrence_key"],
    }


def _cancel_claim(
    db: Database,
    job: dict,
    stamp: datetime,
    *,
    status: str = "cancelled",
    error: str | None = None,
    next_attempt_at: datetime | None = None,
) -> None:
    db.slack_jobs.update_one(
        _claim_filter(job),
        {
            "$set": {
                "status": status,
                "next_attempt_at": next_attempt_at,
                "claim_token": None,
                "lease_until": None,
                "dispatch_state": None,
                "last_error": error,
                "updated_at": stamp,
            }
        },
    )


def _escape(value: object) -> str:
    return html.escape(str(value or ""), quote=False)


def _assignment_task(db: Database, job: dict) -> tuple[dict, dict] | None:
    source_id = job.get("source_id")
    if not isinstance(source_id, str) or not ObjectId.is_valid(source_id):
        return None
    team = job.get("team")
    channel = job.get("channel")
    recipient = job.get("recipient")
    task = db.slack_shared_tasks.find_one(
        {
            "_id": ObjectId(source_id),
            "team": team,
            "channel": channel,
        }
    )
    if task is None or task.get("assignee") != recipient:
        return None
    occurrence = (
        f"assignment:{task.get('assignment_revision', 0)}:{recipient}"
    )
    if occurrence != job.get("occurrence_key"):
        return None
    parent = db.slack_shared_lists.find_one(
        {
            "_id": task.get("parent"),
            "team": team,
            "channel": channel,
        }
    )
    if parent is None:
        return None
    return task, parent


def _assignment_preference_allows(db: Database, team: str, recipient: str) -> bool:
    identity = db.identities.find_one(
        {
            "_id": {
                "issuer": "slack",
                "subject": f"{team}:{recipient}",
            }
        },
        {"account_id": 1},
    )
    if not identity or not isinstance(identity.get("account_id"), ObjectId):
        return True
    settings = db.user_settings.find_one(
        {"account_id": identity["account_id"]},
        {"assignment_dm_enabled": 1},
    )
    return not (settings and settings.get("assignment_dm_enabled") is False)


def _shared_policy_allows_channel(policy: dict, channel: str) -> bool:
    mode = policy.get("sharing_mode")
    if mode == "off":
        return False
    if mode == "selected":
        selected = policy.get("selected_channels")
        if not isinstance(selected, list) or channel not in selected:
            return False
    elif mode != "invited":
        return False
    return True


def _assignment_policy_allows(policy: dict, channel: str) -> bool:
    return (
        _shared_policy_allows_channel(policy, channel)
        and policy.get("assignment_delivery") == "dm"
    )


def _assignment_payload(
    db: Database,
    job: dict,
    stamp: datetime,
) -> dict:
    row = _assignment_task(db, job)
    if row is None:
        return {"action": "cancel"}
    task, _parent = row
    policy = load_policy(db, job.get("team", ""))
    if job.get("policy_revision") != policy.get("revision"):
        return {"action": "cancel"}
    if not _assignment_policy_allows(policy, job.get("channel", "")):
        return {"action": "cancel"}
    if not _assignment_preference_allows(
        db, job.get("team", ""), job.get("recipient", "")
    ):
        return {"action": "cancel"}
    return {
        "action": "send",
        "payload": {
            "channel": job["recipient"],
            "text": (
                "A shared task was assigned to you: "
                f"{_escape(task.get('title'))}"
            ),
            "unfurl_links": False,
            "unfurl_media": False,
        },
    }


def _shared_due_generation(task: dict) -> int:
    value = task.get("due_generation", 0)
    return value if type(value) is int and value >= 0 else 0


def _shared_due_occurrence_key(
    due_generation: int,
    assignee: str,
    due: datetime,
) -> str:
    return f"shared_due:{due_generation}:{assignee}:{occurrence_key(due)}"


def _shared_due_account(
    db: Database,
    team: str,
    recipient: str,
) -> ObjectId | None:
    identity = db.identities.find_one(
        {
            "_id": {
                "issuer": "slack",
                "subject": f"{team}:{recipient}",
            }
        },
        {"account_id": 1},
    )
    account = identity.get("account_id") if identity else None
    return account if isinstance(account, ObjectId) else None


def _deadline_dm_preference_allows(
    db: Database,
    team: str,
    recipient: str,
) -> bool:
    account = _shared_due_account(db, team, recipient)
    if account is None:
        return False
    settings = db.user_settings.find_one(
        {"account_id": account}, {"deadline_dm_enabled": 1}
    )
    return bool(settings and settings.get("deadline_dm_enabled") is True)


def _cancel_shared_due_jobs(
    db: Database,
    stamp: datetime,
    *,
    source_ids: list[str],
    exclude_occurrence: str | None = None,
) -> None:
    if not source_ids:
        return
    query: dict[str, Any] = {
        "kind": SHARED_DUE_KIND,
        "source_id": {"$in": source_ids},
        "$or": [
            {"status": {"$in": ["active", "paused"]}},
            {"status": "leased", "dispatch_state": {"$ne": "sending"}},
        ],
    }
    if exclude_occurrence is not None:
        query["occurrence_key"] = {"$ne": exclude_occurrence}
    db.slack_jobs.update_many(
        query,
        {
            "$set": {
                "status": "cancelled",
                "next_attempt_at": None,
                "claim_token": None,
                "lease_until": None,
                "dispatch_state": None,
                "last_error": "Shared deadline changed.",
                "updated_at": stamp,
            }
        },
    )


def sync_shared_due_job(
    db: Database,
    task_id: str,
    *,
    now: datetime | None = None,
) -> None:
    stamp = stored_utc(now) or current_utc()
    if not isinstance(task_id, str) or not ObjectId.is_valid(task_id):
        return
    task = db.slack_shared_tasks.find_one({"_id": ObjectId(task_id)})
    if task is None:
        _cancel_shared_due_jobs(db, stamp, source_ids=[task_id])
        return
    team = task.get("team")
    channel = task.get("channel")
    assignee = task.get("assignee")
    due_at = stored_utc(task.get("due_at"))
    if (
        not isinstance(team, str)
        or not team
        or not isinstance(channel, str)
        or not channel
        or task.get("status") == "done"
        or not isinstance(assignee, str)
        or not assignee
        or task.get("due_alert_enabled") is not True
        or due_at is None
        or task.get("due_date") is not None
    ):
        _cancel_shared_due_jobs(db, stamp, source_ids=[task_id])
        return
    parent = db.slack_shared_lists.find_one(
        {
            "_id": task.get("parent"),
            "team": team,
            "channel": channel,
        },
        {"task_generation": 1},
    )
    account = _shared_due_account(db, team, assignee)
    if (
        parent is None
        or account is None
        or not _deadline_dm_preference_allows(db, team, assignee)
    ):
        _cancel_shared_due_jobs(db, stamp, source_ids=[task_id])
        return
    generation = _shared_due_generation(task)
    key = _shared_due_occurrence_key(generation, assignee, due_at)
    list_generation = parent.get("task_generation", 0)
    if type(list_generation) is not int or list_generation < 0:
        list_generation = 0
    _cancel_shared_due_jobs(
        db,
        stamp,
        source_ids=[task_id],
        exclude_occurrence=key,
    )
    if due_at <= stamp:
        # Let an already-enqueued current generation reach delivery; never
        # create a catch-up alert for a past deadline.
        return
    job = {
        "team": team,
        "kind": SHARED_DUE_KIND,
        "source_id": task_id,
        "channel": channel,
        "list_id": task.get("parent"),
        "list_generation": list_generation,
        "recipient": assignee,
        "assignee": assignee,
        "account_id": account,
        "occurrence_key": key,
        "due_generation": generation,
        "revision": 0,
        "status": "active",
        "attempts": 0,
        "claim_token": None,
        "lease_until": None,
        "dispatch_state": None,
        "next_attempt_at": due_at,
        "scheduled_at": due_at,
        "created_at": stamp,
        "updated_at": stamp,
    }
    try:
        db.slack_jobs.update_one(
            {
                "team": team,
                "kind": SHARED_DUE_KIND,
                "source_id": task_id,
                "occurrence_key": key,
                "recipient": assignee,
            },
            {"$setOnInsert": job},
            upsert=True,
        )
    except DuplicateKeyError:
        pass


def repair_shared_due_jobs(
    db: Database,
    *,
    now: datetime | None = None,
) -> None:
    stamp = stored_utc(now) or current_utc()
    task_ids: set[str] = set()
    for job in db.slack_jobs.find(
        {
            "kind": SHARED_DUE_KIND,
            "status": {"$in": ["active", "paused"]},
        },
        {"source_id": 1},
    ):
        source_id = job.get("source_id")
        if isinstance(source_id, str) and ObjectId.is_valid(source_id):
            task_ids.add(source_id)
    # shortcut: repair scans alert-enabled shared tasks per poll, batch with limits if task volume grows
    for task in db.slack_shared_tasks.find(
        {
            "due_alert_enabled": True,
            "due_at": {"$type": "date"},
            "status": {"$ne": "done"},
            "assignee": {"$type": "string", "$ne": ""},
        },
        {"_id": 1},
    ):
        task_ids.add(str(task["_id"]))
    for task_id in task_ids:
        sync_shared_due_job(db, task_id, now=stamp)
    policies: dict[str, dict] = {}
    for job in db.slack_jobs.find(
        {
            "kind": SHARED_DUE_KIND,
            "status": {"$in": ["active", "paused"]},
        },
        {"team": 1, "channel": 1, "source_id": 1},
    ):
        team = job.get("team")
        channel = job.get("channel")
        policy = None
        if isinstance(team, str) and team:
            policy = policies.get(team)
            if policy is None:
                policy = load_policy(db, team)
                policies[team] = policy
        if (
            policy is not None
            and isinstance(channel, str)
            and _shared_policy_allows_channel(policy, channel)
        ):
            continue
        source_id = job.get("source_id")
        if isinstance(source_id, str):
            _cancel_shared_due_jobs(db, stamp, source_ids=[source_id])


def _shared_due_task(
    db: Database,
    job: dict,
) -> tuple[dict, dict] | None:
    source_id = job.get("source_id")
    if not isinstance(source_id, str) or not ObjectId.is_valid(source_id):
        return None
    team = job.get("team")
    channel = job.get("channel")
    if (
        not isinstance(team, str)
        or not team
        or not isinstance(channel, str)
        or not channel
    ):
        return None
    task = db.slack_shared_tasks.find_one(
        {
            "_id": ObjectId(source_id),
            "team": team,
            "channel": channel,
        }
    )
    if task is None:
        return None
    list_id = job.get("list_id")
    if not isinstance(list_id, ObjectId) or task.get("parent") != list_id:
        return None
    parent = db.slack_shared_lists.find_one(
        {
            "_id": list_id,
            "team": team,
            "channel": channel,
        }
    )
    if parent is None:
        return None
    return task, parent


def _shared_due_payload(
    db: Database,
    job: dict,
    stamp: datetime,
) -> dict:
    team = job.get("team", "")
    channel = job.get("channel", "")
    recipient = job.get("recipient", "")
    if (
        not isinstance(recipient, str)
        or not recipient
        or job.get("assignee") not in (None, recipient)
    ):
        return {"action": "cancel"}
    row = _shared_due_task(db, job)
    if row is None:
        return {"action": "cancel"}
    task, _parent = row
    due_at = stored_utc(task.get("due_at"))
    if (
        task.get("status") == "done"
        or task.get("assignee") != recipient
        or task.get("due_alert_enabled") is not True
        or due_at is None
        or task.get("due_date") is not None
        or stored_utc(job.get("scheduled_at")) != due_at
    ):
        return {"action": "cancel"}
    generation = _shared_due_generation(task)
    if (
        job.get("due_generation") != generation
        or job.get("occurrence_key")
        != _shared_due_occurrence_key(generation, recipient, due_at)
    ):
        return {"action": "cancel"}
    account = job.get("account_id")
    if (
        not isinstance(account, ObjectId)
        or account != _shared_due_account(db, team, recipient)
        or not _identity_matches(db, team, recipient, account)
    ):
        return {"action": "cancel"}
    if not _deadline_dm_preference_allows(db, team, recipient):
        return {"action": "cancel"}
    policy = load_policy(db, team)
    if not _shared_policy_allows_channel(policy, channel):
        return {"action": "cancel"}
    if due_at > stamp:
        return {"action": "wait", "scheduled_at": due_at}
    from slack_bot.shared import _deadline_text

    title = _escape(task.get("title") or "Shared task")
    deadline = _deadline_text(task)
    text = f"Shared deadline: {title}\n"
    section_text = f"*Shared deadline:* {title}"
    if deadline:
        text += f"{_escape(deadline)}\n"
        section_text += f"\n{_escape(deadline)}"
    text += "Open task to view current details."
    action_value = notification_action_value(
        "shared",
        team,
        recipient,
        str(task["_id"]),
    )
    return {
        "action": "send",
        "payload": {
            "channel": recipient,
            "text": text,
            "blocks": [
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": section_text},
                },
                {
                    "type": "actions",
                    "elements": [
                        {
                            "type": "button",
                            "text": {
                                "type": "plain_text",
                                "text": "Open task",
                            },
                            "action_id": ACTION_OPEN_NOTIFICATION,
                            "value": action_value,
                        }
                    ],
                },
            ],
            "unfurl_links": False,
            "unfurl_media": False,
        },
    }


async def _shared_due_bot_in_channel(client, channel: str) -> bool:
    bot = await _bot_user_id(client)
    if bot is None:
        return False
    members = await _all_members(client, channel)
    return members is not None and bot in members


def _reminder_payload(
    db: Database,
    job: dict,
    stamp: datetime,
) -> dict:
    if not _identity_matches(
        db, job.get("team", ""), job.get("recipient", ""), job.get("account_id")
    ):
        return {"action": "cancel"}
    schedule = job["schedule"]
    expiry = stored_utc(schedule.get("expires_at"))
    if expiry is not None and expiry <= stamp:
        return {"action": "expire"}
    scheduled = stored_utc(job.get("scheduled_at")) or stored_utc(
        job.get("next_attempt_at")
    )
    if scheduled is None or occurrence_key(scheduled) != job["occurrence_key"]:
        return {"action": "cancel"}
    if (
        schedule.get("cron")
        and job.get("attempts", 0) == 0
        and scheduled < stamp - DOWNTIME_GRACE
    ):
        try:
            future = next_occurrence(schedule, stamp)
        except ReminderScheduleError:
            future = None
        if future is None:
            return {"action": "expire"}
        return {"action": "reschedule", "future": future}
    if scheduled > stamp:
        return {"action": "wait", "scheduled_at": scheduled}
    title = _escape(job.get("title"))
    action_value = notification_action_value(
        "reminder",
        job["team"],
        job["recipient"],
        str(job["_id"]),
    )
    return {
        "action": "send",
        "payload": {
            "channel": job["recipient"],
            "text": (
                f"Reminder: {title}\n"
                "Open reminder to view its current details."
            ),
            "blocks": [
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": f"*Reminder:* {title}",
                    },
                },
                {
                    "type": "actions",
                    "elements": [
                        {
                            "type": "button",
                            "text": {
                                "type": "plain_text",
                                "text": "Open reminder",
                            },
                            "action_id": ACTION_OPEN_NOTIFICATION,
                            "value": action_value,
                        }
                    ],
                },
            ],
            "unfurl_links": False,
            "unfurl_media": False,
        },
    }


def _todo_payload(db: Database, job: dict, stamp: datetime) -> dict:
    account = job.get("account_id")
    team = job.get("team", "")
    recipient = job.get("recipient", "")
    if not isinstance(account, ObjectId) or not _identity_matches(
        db, team, recipient, account
    ):
        return {"action": "cancel"}
    row = get_personal(db, account, str(job.get("source_id")))
    if row is None:
        return {"action": "cancel"}
    todo, parent = row
    if parent.get("scope") != "personal" or parent.get("user_id") != account:
        return {"action": "cancel"}
    valid = _valid_todo_alert(todo)
    if valid is None:
        return {"action": "cancel"}
    alert, due = valid
    if (
        alert["team"] != team
        or alert["recipient"] != recipient
        or occurrence_key(due) != job["occurrence_key"]
        or stored_utc(job.get("scheduled_at")) != due
    ):
        return {"action": "cancel"}
    if due > stamp:
        return {"action": "wait", "scheduled_at": due}
    title = _escape(todo.get("title") or "Task")
    action_value = notification_action_value(
        "todo",
        team,
        recipient,
        str(todo["_id"]),
    )
    return {
        "action": "send",
        "payload": {
            "channel": recipient,
            "text": (
                f"Task due: {title}\n"
                "Open task to view its current details."
            ),
            "blocks": [
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": f"*Task due:* {title}",
                    },
                },
                {
                    "type": "actions",
                    "elements": [
                        {
                            "type": "button",
                            "text": {
                                "type": "plain_text",
                                "text": "Open task",
                            },
                            "action_id": ACTION_OPEN_NOTIFICATION,
                            "value": action_value,
                        }
                    ],
                },
            ],
            "unfurl_links": False,
            "unfurl_media": False,
        },
    }


def _habit_payload(db: Database, job: dict, stamp: datetime) -> dict:
    from slack_bot import habits as slack_habits

    account = job.get("account_id")
    team = job.get("team", "")
    recipient = job.get("recipient", "")
    if not isinstance(account, ObjectId) or not _identity_matches(
        db, team, recipient, account
    ):
        return {"action": "cancel"}
    source_id = str(job.get("source_id") or "")
    if not ObjectId.is_valid(source_id):
        return {"action": "cancel"}
    habit = db.habits.find_one(
        {
            "_id": ObjectId(source_id),
            "scope": "personal",
            "user_id": account,
            "account_id": account,
        }
    )
    if habit is None:
        return {"action": "cancel"}
    zone_name = slack_habits.saved_timezone(db, account)
    reminder_time = habit.get("reminder_time")
    if (
        zone_name is None
        or not isinstance(reminder_time, str)
        or reminder_time != job.get("reminder_time")
        or zone_name != job.get("timezone")
        or habit.get("slack_team") not in (None, team)
        or habit.get("slack_recipient") not in (None, recipient)
    ):
        return {"action": "cancel"}
    scheduled = stored_utc(job.get("scheduled_at"))
    if scheduled is None:
        return {"action": "cancel"}
    local_date = scheduled.astimezone(ZoneInfo(zone_name)).date()
    if job.get("occurrence_key") != local_date.isoformat():
        return {"action": "cancel"}
    if scheduled < stamp - DOWNTIME_GRACE:
        future = _habit_next(reminder_time, zone_name, stamp)
        if future is None:
            return {"action": "cancel"}
        return {
            "action": "reschedule",
            "future": future,
            "occurrence_key": _habit_local_date(future, zone_name),
        }
    status = slack_habits.status_on_date(habit, local_date, zone_name)
    if status in ("complete", "skip"):
        future = _habit_next(reminder_time, zone_name, max(stamp, scheduled))
        if future is None:
            return {"action": "cancel"}
        return {
            "action": "reschedule",
            "future": future,
            "occurrence_key": _habit_local_date(future, zone_name),
        }
    if scheduled > stamp:
        return {"action": "wait", "scheduled_at": scheduled}
    local_today = stamp.astimezone(ZoneInfo(zone_name)).date()
    text, blocks = slack_habits.habit_checkin_blocks(
        habit,
        team=team,
        user=recipient,
        prompted_day=local_date,
        timezone=zone_name,
        today=local_today,
    )
    return {
        "action": "send",
        "payload": {
            "channel": recipient,
            "text": text,
            "blocks": blocks,
            "unfurl_links": False,
            "unfurl_media": False,
        },
    }


def _completed_phase(
    timer: dict,
    session_id: object,
    phase_id: object,
) -> dict | None:
    candidates: list[dict] = []
    last = timer.get("last_completed")
    if isinstance(last, dict):
        candidates.append(last)
    history = timer.get("completed_phases")
    if isinstance(history, list):
        candidates.extend(
            entry for entry in history if isinstance(entry, dict)
        )
    for entry in reversed(candidates):
        if (
            entry.get("session_id") == session_id
            and entry.get("phase_id") == phase_id
        ):
            return entry
    return None


def _pomodoro_payload(db: Database, job: dict, stamp: datetime) -> dict:
    account = job.get("account_id")
    team = str(job.get("team") or "")
    recipient = str(job.get("recipient") or "")
    if not isinstance(account, ObjectId) or not _identity_matches(
        db, team, recipient, account
    ):
        return {"action": "cancel"}
    timer = db.slack_pomodoros.find_one(
        {"team": team, "account_id": account}
    )
    if timer is None:
        return {"action": "cancel"}
    scheduled = stored_utc(job.get("scheduled_at"))
    if scheduled is None:
        return {"action": "cancel"}
    session_id = job.get("session_id")
    phase_id = job.get("phase_id")
    completed = _completed_phase(timer, session_id, phase_id)
    if completed is None:
        if (
            timer.get("state") != "running"
            or timer.get("session_id") != session_id
            or timer.get("phase_id") != phase_id
            or stored_utc(timer.get("end_at")) != scheduled
            or timer.get("revision") != job.get("revision")
        ):
            return {"action": "cancel"}
        if scheduled > stamp:
            return {"action": "wait", "scheduled_at": scheduled}
        from slack_bot import pomodoro

        updated = pomodoro.reconcile_due(db, team, account, stamp)
        if updated is None:
            return {"action": "cancel"}
        timer = updated
        completed = _completed_phase(timer, session_id, phase_id)
        if completed is None:
            return {"action": "cancel"}
    if scheduled > stamp:
        return {"action": "wait", "scheduled_at": scheduled}
    mode = str(completed.get("mode") or timer.get("mode") or "focus")
    if mode == "focus":
        summary = (
            "Focus complete. "
            f"Current streak: {int(timer.get('streak') or 0)}. "
            f"Best: {int(timer.get('best_streak') or 0)}."
        )
    else:
        summary = "Break complete. Ready for your next focus session."
    action_value = notification_action_value(
        "timer",
        team,
        recipient,
        str(timer.get("session_id") or session_id),
        occurrence=str(phase_id),
    )
    return {
        "action": "send",
        "payload": {
            "channel": recipient,
            "text": (
                f"{summary} "
                "Open the timer to continue from its current state."
            ),
            "blocks": [
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": f"*{_escape(summary)}*",
                    },
                },
                {
                    "type": "actions",
                    "elements": [
                        {
                            "type": "button",
                            "text": {
                                "type": "plain_text",
                                "text": "Open timer",
                            },
                            "action_id": ACTION_OPEN_NOTIFICATION,
                            "value": action_value,
                        }
                    ],
                },
            ],
            "unfurl_links": False,
            "unfurl_media": False,
        },
    }


def _source_action(db: Database, job: dict, stamp: datetime) -> dict:
    current = db.slack_jobs.find_one(_claim_filter(job))
    if current is None:
        return {"action": "skip"}
    if current["kind"] == REMINDER_KIND:
        return _reminder_payload(db, current, stamp)
    if current["kind"] == TODO_KIND:
        return _todo_payload(db, current, stamp)
    if current["kind"] == HABIT_KIND:
        return _habit_payload(db, current, stamp)
    if current["kind"] == POMODORO_KIND:
        return _pomodoro_payload(db, current, stamp)
    if current["kind"] == ASSIGNMENT_KIND:
        return _assignment_payload(db, current, stamp)
    if current["kind"] == SHARED_DUE_KIND:
        return _shared_due_payload(db, current, stamp)
    return {"action": "cancel"}


def _prepare_claim(db: Database, job: dict, stamp: datetime) -> dict:
    action = _source_action(db, job, stamp)
    kind = action["action"]
    if kind == "send":
        return {"action": "send"}
    if kind == "skip":
        return action
    if kind == "reschedule":
        future = action["future"]
        next_key = action.get("occurrence_key") or occurrence_key(future)
        try:
            db.slack_jobs.update_one(
                _claim_filter(job),
                {
                    "$set": {
                        "status": "active",
                        "occurrence_key": next_key,
                        "scheduled_at": future,
                        "next_attempt_at": future,
                        "attempts": 0,
                        "claim_token": None,
                        "lease_until": None,
                        "dispatch_state": None,
                        "last_error": None,
                        "updated_at": stamp,
                    }
                },
            )
        except DuplicateKeyError:
            _cancel_claim(
                db,
                job,
                stamp,
                status="cancelled",
                next_attempt_at=None,
            )
    elif kind == "wait":
        db.slack_jobs.update_one(
            _claim_filter(job),
            {
                "$set": {
                    "status": "active",
                    "next_attempt_at": action["scheduled_at"],
                    "claim_token": None,
                    "lease_until": None,
                    "dispatch_state": None,
                    "updated_at": stamp,
                }
            },
        )
    elif kind == "expire":
        _cancel_claim(db, job, stamp, status="expired", next_attempt_at=None)
    else:
        _cancel_claim(db, job, stamp, status="cancelled", next_attempt_at=None)
    return {"action": "skip"}


def _recover_due(db: Database, stamp: datetime) -> None:
    for job in db.slack_jobs.find(
        {
            "status": "leased",
            "lease_until": {"$lte": stamp},
        }
    ):
        send_started = job.get("dispatch_state") == "sending"
        updates = {
            "claim_token": None,
            "lease_until": None,
            "dispatch_state": None,
            "updated_at": stamp,
        }
        if send_started:
            updates.update(
                status="uncertain",
                next_attempt_at=None,
                last_error=UNKNOWN_DELIVERY_WARNING,
            )
        else:
            updates.update(status="active", next_attempt_at=stamp)
        db.slack_jobs.update_one(
            {
                "_id": job["_id"],
                "status": "leased",
                "claim_token": job.get("claim_token"),
                "revision": job.get("revision"),
                "occurrence_key": job.get("occurrence_key"),
                "dispatch_state": job.get("dispatch_state"),
            },
            {"$set": updates},
        )
    for job in db.slack_jobs.find(
        {
            "kind": REMINDER_KIND,
            "status": "paused",
            "paused_until": {"$type": "date", "$lte": stamp},
            "next_attempt_at": {"$lte": stamp},
        }
    ):
        db.slack_jobs.update_one(
            {
                "_id": job["_id"],
                "status": "paused",
                "revision": job.get("revision"),
                "paused_until": job.get("paused_until"),
            },
            {
                "$set": _resumed_state(job, stamp),
                "$inc": {"revision": 1},
            },
        )


def _claim_next(db: Database, stamp: datetime) -> dict | None:
    return db.slack_jobs.find_one_and_update(
        {
            "status": "active",
            "next_attempt_at": {"$lte": stamp},
            "$or": [
                {"kind": REMINDER_KIND},
                {"kind": TODO_KIND},
                {"kind": HABIT_KIND},
                {"kind": POMODORO_KIND},
                {"kind": ASSIGNMENT_KIND},
                {"kind": SHARED_DUE_KIND},
            ],
        },
        {
            "$set": {
                "status": "leased",
                "claim_token": uuid4().hex,
                "lease_until": stamp + timedelta(seconds=LEASE_SECONDS),
                "dispatch_state": "claimed",
                "updated_at": stamp,
            }
        },
        sort=[("next_attempt_at", 1), ("_id", 1)],
        return_document=ReturnDocument.AFTER,
    )


def _rate_key(team: str) -> str:
    return f"{team}:chat.postMessage"


def _reserve_rate_slot(
    db: Database,
    team: str,
    stamp: datetime,
) -> tuple[bool, datetime]:
    key = _rate_key(team)
    slot = stamp + timedelta(seconds=1)
    for _ in range(4):
        current = db.slack_rate_limits.find_one({"_id": key})
        if current is None:
            try:
                db.slack_rate_limits.insert_one(
                    {"_id": key, "next_allowed_at": slot, "updated_at": stamp}
                )
                return True, stamp
            except DuplicateKeyError:
                continue
        next_allowed = stored_utc(current.get("next_allowed_at")) or stamp
        if next_allowed > stamp:
            return False, next_allowed
        updated = db.slack_rate_limits.find_one_and_update(
            {
                "_id": key,
                "$or": [
                    {"next_allowed_at": {"$exists": False}},
                    {"next_allowed_at": {"$lte": stamp}},
                ],
            },
            {"$set": {"next_allowed_at": slot, "updated_at": stamp}},
            return_document=ReturnDocument.AFTER,
        )
        if updated is not None:
            return True, stamp
    current = db.slack_rate_limits.find_one({"_id": key}) or {}
    return False, stored_utc(current.get("next_allowed_at")) or slot


def _wait_for_rate_slot(
    db: Database,
    job: dict,
    next_allowed: datetime,
    stamp: datetime,
) -> None:
    db.slack_jobs.update_one(
        _claim_filter(job),
        {
            "$set": {
                "status": "active",
                "next_attempt_at": max(
                    stored_utc(next_allowed) or stamp,
                    stamp + timedelta(seconds=1),
                ),
                "claim_token": None,
                "lease_until": None,
                "dispatch_state": None,
                "updated_at": stamp,
            }
        },
    )


def _reschedule_claim(
    db: Database,
    job: dict,
    future: datetime,
    stamp: datetime,
    *,
    next_key: str | None = None,
) -> None:
    try:
        db.slack_jobs.update_one(
            _claim_filter(job),
            {
                "$set": {
                    "status": "active",
                    "occurrence_key": next_key or occurrence_key(future),
                    "scheduled_at": future,
                    "next_attempt_at": future,
                    "attempts": 0,
                    "claim_token": None,
                    "lease_until": None,
                    "dispatch_state": None,
                    "last_error": None,
                    "updated_at": stamp,
                }
            },
        )
    except DuplicateKeyError:
        _cancel_claim(
            db,
            job,
            stamp,
            status="cancelled",
            next_attempt_at=None,
        )


def _extend_rate_limit(
    db: Database,
    team: str,
    until: datetime,
    stamp: datetime,
) -> None:
    db.slack_rate_limits.update_one(
        {"_id": _rate_key(team)},
        {
            "$max": {"next_allowed_at": until},
            "$set": {"updated_at": stamp},
        },
        upsert=True,
    )


def _mark_sending(
    db: Database,
    job: dict,
    stamp: datetime,
) -> dict | None:
    return db.slack_jobs.find_one_and_update(
        {
            **_claim_filter(job),
            "dispatch_state": "claimed",
            "lease_until": {"$gt": stamp},
        },
        {
            "$set": {
                "dispatch_state": "sending",
                "send_started_at": stamp,
                "last_attempt_at": stamp,
                "updated_at": stamp,
            },
            "$inc": {"attempts": 1},
        },
        return_document=ReturnDocument.AFTER,
    )


def _response_data(response: object) -> dict:
    data = getattr(response, "data", response)
    return dict(data) if isinstance(data, dict) else {}


def _record_success(
    db: Database,
    job: dict,
    data: dict,
    stamp: datetime,
) -> bool:
    updates: dict[str, Any] = {
        "claim_token": None,
        "lease_until": None,
        "dispatch_state": None,
        "last_error": None,
        "channel_id": data.get("channel") if isinstance(data.get("channel"), str) else job["recipient"],
        "message_ts": data.get("ts") if isinstance(data.get("ts"), str) else None,
        "delivered_at": stamp,
        "updated_at": stamp,
    }
    if job["kind"] == REMINDER_KIND and job["schedule"].get("cron"):
        try:
            future = next_occurrence(job["schedule"], stamp)
        except ReminderScheduleError:
            future = None
        if future is None:
            updates.update(
                status="expired",
                next_attempt_at=None,
                paused_until=None,
            )
        else:
            updates.update(
                status="active",
                occurrence_key=occurrence_key(future),
                scheduled_at=future,
                next_attempt_at=future,
                attempts=0,
                paused_until=None,
            )
    elif job["kind"] == REMINDER_KIND:
        updates.update(status="delivered", next_attempt_at=None, paused_until=None)
    elif job["kind"] == HABIT_KIND:
        reminder_time = job.get("reminder_time")
        zone_name = job.get("timezone")
        future = None
        if isinstance(reminder_time, str) and isinstance(zone_name, str):
            future = _habit_next(reminder_time, zone_name, stamp)
        if future is None:
            updates.update(status="cancelled", next_attempt_at=None)
        else:
            updates.update(
                status="active",
                occurrence_key=_habit_local_date(future, zone_name),
                scheduled_at=future,
                next_attempt_at=future,
                attempts=0,
            )
    else:
        updates.update(status="delivered", next_attempt_at=None)
    result = db.slack_jobs.update_one(
        {
            **_claim_filter(job),
            "dispatch_state": "sending",
            "lease_until": {"$gt": stamp},
        },
        {"$set": updates},
    )
    return result.matched_count == 1


def _record_failure(
    db: Database,
    job: dict,
    stamp: datetime,
    *,
    status: str,
    next_attempt_at: datetime | None,
    error: str,
) -> bool:
    result = db.slack_jobs.update_one(
        {**_claim_filter(job), "dispatch_state": "sending"},
        {
            "$set": {
                "status": status,
                "next_attempt_at": next_attempt_at,
                "claim_token": None,
                "lease_until": None,
                "dispatch_state": None,
                "last_error": error,
                "updated_at": stamp,
            }
        },
    )
    return result.matched_count == 1


def _error_status(exc: BaseException) -> int | None:
    for candidate in (exc, getattr(exc, "response", None)):
        value = None
        if isinstance(candidate, dict):
            value = candidate.get("status_code", candidate.get("status"))
        elif candidate is not None:
            value = getattr(candidate, "status_code", getattr(candidate, "status", None))
        if isinstance(value, int):
            return value
    return None


def _response_header(
    exc: BaseException,
    name: str,
) -> object | None:
    for candidate in (exc, getattr(exc, "response", None)):
        if candidate is None:
            continue
        headers = (
            candidate.get("headers")
            if isinstance(candidate, dict)
            else getattr(candidate, "headers", None)
        )
        if headers is not None and hasattr(headers, "items"):
            for key, value in headers.items():
                if str(key).lower() == name.lower():
                    return value
        elif headers is not None:
            value = getattr(headers, name, None)
            if value is None and hasattr(headers, "get"):
                value = headers.get(name)
            if value is not None:
                return value
    return getattr(exc, "retry_after", None)


def _retry_after_seconds(exc: BaseException) -> float | None:
    value = _response_header(exc, "Retry-After")
    if value is None:
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        try:
            parsed = parsedate_to_datetime(str(value))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            seconds = (parsed - datetime.now(UTC)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return None
    return max(0.0, seconds)


async def _auth_team(client) -> tuple[bool, str | None]:
    auth_test = getattr(client, "auth_test", None)
    if auth_test is None:
        return True, None
    try:
        response = await asyncio.wait_for(
            auth_test(),
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
    except Exception:
        return False, None
    data = _response_data(response)
    team = data.get("team_id")
    if data.get("ok") is True and isinstance(team, str) and team:
        return True, team
    return False, None


async def deliver_due(
    db: Database,
    client,
    now: datetime,
) -> int:
    stamp = stored_utc(now)
    if stamp is None:
        raise ValueError("deliver_due requires an aware or UTC datetime.")
    await asyncio.to_thread(repair_todo_jobs, db, now=stamp)
    await asyncio.to_thread(repair_habit_jobs, db, now=stamp)
    await asyncio.to_thread(repair_pomodoro_jobs, db, now=stamp)
    await asyncio.to_thread(repair_shared_due_jobs, db, now=stamp)
    await asyncio.to_thread(_recover_due, db, stamp)
    confirmed = 0
    auth_checked = False
    auth_ok = True
    bot_team: str | None = None
    for _ in range(MAX_JOBS_PER_SCAN):
        job = await asyncio.to_thread(_claim_next, db, stamp)
        if job is None:
            break
        prepared = await asyncio.to_thread(_prepare_claim, db, job, stamp)
        if prepared["action"] != "send":
            continue
        if not auth_checked:
            auth_ok, bot_team = await _auth_team(client)
            auth_checked = True
        if not auth_ok:
            await asyncio.to_thread(
                _cancel_claim,
                db,
                job,
                stamp,
                status="active",
                error="Slack installation verification is temporarily unavailable.",
                next_attempt_at=stamp + timedelta(seconds=5),
            )
            break
        if bot_team is not None and bot_team != job["team"]:
            await asyncio.to_thread(
                _cancel_claim,
                db,
                job,
                stamp,
                status="failed",
                error="The bot installation does not match this workspace.",
                next_attempt_at=None,
            )
            continue
        allowed, next_allowed = await asyncio.to_thread(
            _reserve_rate_slot, db, job["team"], stamp
        )
        if not allowed:
            await asyncio.to_thread(
                _wait_for_rate_slot, db, job, next_allowed, stamp
            )
            break
        checked = await asyncio.to_thread(_source_action, db, job, stamp)
        if checked["action"] != "send":
            if checked["action"] == "cancel":
                await asyncio.to_thread(
                    _cancel_claim,
                    db,
                    job,
                    stamp,
                    status="cancelled",
                    next_attempt_at=None,
                )
            elif checked["action"] == "expire":
                await asyncio.to_thread(
                    _cancel_claim,
                    db,
                    job,
                    stamp,
                    status="expired",
                    next_attempt_at=None,
                )
            elif checked["action"] == "reschedule":
                await asyncio.to_thread(
                    _reschedule_claim,
                    db,
                    job,
                    checked["future"],
                    stamp,
                    next_key=checked.get("occurrence_key"),
                )
            elif checked["action"] == "wait":
                await asyncio.to_thread(
                    _wait_for_rate_slot,
                    db,
                    job,
                    checked["scheduled_at"],
                    stamp,
                )
            continue
        if job.get("kind") == ASSIGNMENT_KIND:
            evidence = await asyncio.to_thread(
                _assignment_task, db, job
            )
            policy = (
                await asyncio.to_thread(load_policy, db, job.get("team", ""))
                if evidence is not None
                else None
            )
            allowed = (
                evidence is not None
                and policy is not None
                and job.get("policy_revision") == policy.get("revision")
                and _assignment_policy_allows(
                    policy, job.get("channel", "")
                )
                and await _can_share_policy(
                    client,
                    job.get("team", ""),
                    job.get("channel", ""),
                    job.get("recipient", ""),
                    policy,
                )
                and await asyncio.to_thread(
                    _assignment_preference_allows,
                    db,
                    job.get("team", ""),
                    job.get("recipient", ""),
                )
            )
            if not allowed:
                await asyncio.to_thread(
                    _cancel_claim,
                    db,
                    job,
                    stamp,
                    status="cancelled",
                    next_attempt_at=None,
                    error="Assignment access or preference changed.",
                )
                continue
            checked = await asyncio.to_thread(
                _assignment_payload, db, job, stamp
            )
            if checked.get("action") != "send":
                await asyncio.to_thread(
                    _cancel_claim,
                    db,
                    job,
                    stamp,
                    status="cancelled",
                    next_attempt_at=None,
                    error="Assignment changed.",
                )
                continue
        if job.get("kind") == SHARED_DUE_KIND:
            policy = await asyncio.to_thread(
                load_policy, db, job.get("team", "")
            )
            allowed = (
                _shared_policy_allows_channel(
                    policy, job.get("channel", "")
                )
                and await _can_share_policy(
                    client,
                    job.get("team", ""),
                    job.get("channel", ""),
                    job.get("recipient", ""),
                    policy,
                )
                and await _shared_due_bot_in_channel(
                    client, job.get("channel", "")
                )
            )
            if not allowed:
                await asyncio.to_thread(
                    _cancel_claim,
                    db,
                    job,
                    stamp,
                    status="cancelled",
                    next_attempt_at=None,
                    error="Deadline access or consent changed.",
                )
                continue
            checked = await asyncio.to_thread(
                _shared_due_payload, db, job, stamp
            )
            if checked.get("action") != "send":
                await asyncio.to_thread(
                    _cancel_claim,
                    db,
                    job,
                    stamp,
                    status="cancelled",
                    next_attempt_at=None,
                    error="Deadline access or consent changed.",
                )
                continue
        sending = await asyncio.to_thread(_mark_sending, db, job, stamp)
        if sending is None:
            continue
        try:
            response = await asyncio.wait_for(
                client.chat_postMessage(**checked["payload"]),
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            status = _error_status(exc)
            if status is None:
                await asyncio.to_thread(
                    _record_failure,
                    db,
                    sending,
                    stamp,
                    status="uncertain",
                    next_attempt_at=None,
                    error=UNKNOWN_DELIVERY_WARNING,
                )
                continue
            attempt = sending.get("attempts", 1)
            server_delay = _retry_after_seconds(exc)
            transient = status in (408, 429) or 500 <= status < 600
            if transient:
                base_delay = (
                    RETRY_DELAYS[attempt - 1]
                    if attempt <= len(RETRY_DELAYS)
                    else None
                )
                if base_delay is not None:
                    delay = max(float(base_delay), server_delay or 0.0)
                    next_attempt = stamp + timedelta(seconds=delay)
                    if status == 429:
                        await asyncio.to_thread(
                            _extend_rate_limit,
                            db,
                            sending["team"],
                            next_attempt,
                            stamp,
                        )
                    await asyncio.to_thread(
                        _record_failure,
                        db,
                        sending,
                        stamp,
                        status="active",
                        next_attempt_at=next_attempt,
                        error=f"Slack temporarily rejected delivery (HTTP {status}).",
                    )
                    continue
            if status == 429 and server_delay:
                await asyncio.to_thread(
                    _extend_rate_limit,
                    db,
                    sending["team"],
                    stamp + timedelta(seconds=server_delay),
                    stamp,
                )
            await asyncio.to_thread(
                _record_failure,
                db,
                sending,
                stamp,
                status="failed",
                next_attempt_at=None,
                error=f"Slack rejected delivery (HTTP {status}).",
            )
            continue
        data = _response_data(response)
        if data.get("ok") is not True:
            error_name = str(data.get("error") or "unknown")
            transient = error_name in ("ratelimited", "internal_error", "service_unavailable")
            attempt = sending.get("attempts", 1)
            if transient and attempt <= len(RETRY_DELAYS):
                delay = RETRY_DELAYS[attempt - 1]
                next_attempt = stamp + timedelta(seconds=delay)
                if error_name == "ratelimited":
                    await asyncio.to_thread(
                        _extend_rate_limit,
                        db,
                        sending["team"],
                        next_attempt,
                        stamp,
                    )
                await asyncio.to_thread(
                    _record_failure,
                    db,
                    sending,
                    stamp,
                    status="active",
                    next_attempt_at=next_attempt,
                    error="Slack temporarily rejected delivery.",
                )
            else:
                await asyncio.to_thread(
                    _record_failure,
                    db,
                    sending,
                    stamp,
                    status="failed",
                    next_attempt_at=None,
                    error="Slack rejected delivery.",
                )
            continue
        await asyncio.to_thread(_record_success, db, sending, data, stamp)
        confirmed += 1
    return confirmed


async def delivery_loop(
    db: Database,
    client,
    *,
    interval: float = 1.0,
    stop: asyncio.Event | None = None,
) -> None:
    stop_event = stop or asyncio.Event()
    while not stop_event.is_set():
        await asyncio.sleep(interval)
        if stop_event.is_set():
            break
        try:
            await deliver_due(db, client, current_utc())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Slack reminder scan failed category=%s",
                type(exc).__name__,
            )
