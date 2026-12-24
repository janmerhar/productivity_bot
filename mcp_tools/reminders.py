import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from threading import Event
from uuid import uuid4

from bson import ObjectId
from cryptography.fernet import InvalidToken
from fastmcp.exceptions import ToolError
from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import PyMongoError

from mcp_tools.events import _now, active_subscription, todo_due_event
from mcp_tools.webhook import send_event
from services.todo_service import get_personal


logger = logging.getLogger(__name__)
RETRY_DELAYS = (30, 60, 120)
MONITOR_FIRST = "Ask ChatGPT to monitor your todo reminders in this chat first."


def stored_time(value: datetime | str | None) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    # PyMongo returns naive UTC datetimes by default.
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def parse_time(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is not None:
            utc = parsed.astimezone(UTC)
            # Compare at MongoDB's millisecond precision, including on retries.
            return utc.replace(microsecond=utc.microsecond // 1000 * 1000)
    except (ValueError, OverflowError):
        pass
    raise ToolError("Use an ISO 8601 date and time with a UTC offset or Z.")


def reminder_time(due_at: datetime | None, minutes: int | None, fixed: str | None) -> datetime:
    if minutes is not None and fixed is not None:
        raise ToolError("Choose either remind_before_minutes or remind_at.")
    if due_at is None:
        raise ToolError("Set a due date before scheduling a reminder.")
    if minutes is None:
        if not fixed:
            raise ToolError("Provide a reminder time or omit remind_at.")
        return parse_time(fixed)
    try:
        return due_at - timedelta(minutes=minutes)
    except OverflowError:
        raise ToolError("Reminder offset is too large.") from None


def validate_reminder(remind_at: datetime, due_at: datetime | None, now: datetime) -> None:
    if due_at is None or not now < remind_at <= due_at:
        raise ToolError("Choose a future reminder at or before the due date, or clear the reminder.")


def schedule_reminder(
    db: Database,
    user_id: ObjectId,
    remind_at: datetime,
    due_at: datetime | None,
    minutes: int | None,
    item: dict | None = None,
) -> dict:
    now = _now()
    validate_reminder(remind_at, due_at, now)
    subscription = active_subscription(db, user_id, now)
    if subscription is None:
        raise ToolError(MONITOR_FIRST)
    previous = item.get("reminder") if item else None
    if previous:
        if (
            previous["generation"] != subscription["generation"]
            or previous["subscription_id"] != subscription["_id"]
        ):
            raise ToolError("Monitoring changed. Clear the old reminder before scheduling it again.")
        if (
            previous["remind_before_minutes"] == minutes
            and stored_time(item["remind_at"]) == remind_at
        ):
            return previous
    return {
        "subscription_id": subscription["_id"],
        "generation": subscription["generation"],
        "event_id": uuid4().hex,
        "state": "pending",
        "attempts": 0,
        "next_attempt_at": remind_at,
        "remind_before_minutes": minutes,
    }


def reminder_changes(
    db: Database,
    user_id: ObjectId,
    item: dict,
    due: datetime | None,
    minutes: int | None,
    fixed: str | None,
) -> dict:
    previous = item.get("reminder")
    if fixed == "" and minutes is None:
        return {"remind_at": None, "reminder": None}
    if minutes is None and fixed is None:
        if not previous or due == stored_time(item.get("due_at")):
            return {}
        if due is None or previous["state"] != "pending":
            return {"remind_at": None, "reminder": None}
        minutes = previous["remind_before_minutes"]
        if minutes is None:
            validate_reminder(stored_time(item["remind_at"]), due, _now())
            return {}

    if item.get("status") == "done":
        raise ToolError("Reopen the task before scheduling a reminder.")
    alert = reminder_time(due, minutes, fixed)
    reminder = schedule_reminder(db, user_id, alert, due, minutes, item)
    if reminder is previous:
        return {}
    return {"remind_at": alert, "reminder": reminder}


def _delivery_target(db: Database, item: dict, now: datetime | None) -> tuple[ObjectId, dict, dict] | None:
    reminder = item["reminder"]
    if not isinstance(item.get("list_id"), ObjectId):
        return None
    parent = db.todo_lists.find_one({"_id": item["list_id"], "scope": "personal"})
    if not parent or not isinstance(parent.get("user_id"), ObjectId):
        return None
    owner = parent["user_id"]
    row = get_personal(db, owner, str(item["_id"]))
    if not row:
        return None
    current = row[0]
    schedule = current.get("reminder") or {}
    due = stored_time(current.get("due_at"))
    alert = stored_time(current.get("remind_at"))
    if (
        schedule.get("state") != "pending"
        or schedule.get("event_id") != reminder["event_id"]
        or schedule.get("claim_token") != reminder["claim_token"]
        or current.get("status") == "done"
        or not alert or not due or alert > due or alert > (now or _now())
    ):
        return None
    subscription = active_subscription(db, owner, now or _now())
    if (
        not subscription
        or subscription["_id"] != reminder["subscription_id"]
        or subscription["generation"] != reminder["generation"]
    ):
        return None
    # A list can disappear independently of the todo during authorization.
    if not db.todo_lists.find_one({"_id": current["list_id"], "user_id": owner, "scope": "personal"}):
        return None
    return owner, subscription, current


def deliver_due(
    db: Database,
    now: datetime | None,
    send: Callable[[dict, dict], int],
    *,
    stop: Event | None = None,
) -> int:
    attempted = failed = 0
    cutoff = now or _now()
    for _ in range(50):
        if stop and stop.is_set():
            break
        # A slow batch must not reuse the first claim's lease or authorization time.
        started = now or _now()
        token = uuid4().hex
        item = db.todos.find_one_and_update(
            {"reminder.state": "pending", "reminder.next_attempt_at": {"$lte": cutoff}},
            {"$set": {
                "reminder.next_attempt_at": started + timedelta(seconds=60),
                "reminder.claim_token": token,
            }},
            sort=[("reminder.next_attempt_at", 1)],
            return_document=ReturnDocument.AFTER,
        )
        if not item:
            break
        reminder = item["reminder"]
        claim = {
            "_id": item["_id"], "reminder.state": "pending",
            "reminder.event_id": reminder["event_id"], "reminder.claim_token": token,
        }
        if reminder["attempts"] > len(RETRY_DELAYS):
            # The last attempt was interrupted before its outcome was persisted.
            db.todos.update_one(claim, {"$set": {"reminder.state": "failed"}})
            failed += 1
            continue
        try:
            target = _delivery_target(db, item, now)
        except (PyMongoError, InvalidToken, RuntimeError, ValueError):
            logger.warning("Reminder verification unavailable. Deferring delivery.")
            continue
        if not target:
            db.todos.update_one(
                {**claim, "list_id": {"$eq": item.get("list_id")}},
                {"$set": {"reminder.state": "cancelled"}},
            )
            continue
        owner, subscription, current = target
        # Count before sending so a crash cannot reset the retry budget.
        ready = db.todos.find_one_and_update(
            {
                **claim, "list_id": current["list_id"], "revision": current.get("revision"),
                "status": {"$ne": "done"}, "reminder.next_attempt_at": {"$gt": now or _now()},
            },
            {"$inc": {"reminder.attempts": 1}},
        )
        if not ready:
            continue
        event = todo_due_event(ready, stored_time(ready["due_at"]), stored_time(ready["remind_at"]))
        attempted += 1
        try:
            status = send(subscription, event)
        except OSError:
            status = 503
        except ValueError:
            status = 400

        retry = status in (408, 429) or 500 <= status < 600
        attempt = reminder["attempts"]
        if 200 <= status < 300:
            changes = {"reminder.state": "accepted"}
        elif retry and attempt < len(RETRY_DELAYS):
            delay = timedelta(seconds=RETRY_DELAYS[attempt])
            changes = {"reminder.next_attempt_at": (now or _now()) + delay}
        else:
            changes = {"reminder.state": "failed"}
        result = db.todos.update_one(claim, {"$set": changes, "$unset": {"reminder.claim_token": ""}})
        if result.matched_count and changes.get("reminder.state") == "failed":
            failed += 1
            if status == 410:
                db.mcp_subscriptions.delete_one({
                    "_id": owner, "subscription_id": subscription["_id"],
                    "generation": subscription["generation"],
                })
    if failed:
        logger.warning("Reminder deliveries failed permanently: %d", failed)
    return attempted


def run_worker(db: Database, stop: Event) -> None:
    indexed = False
    while not stop.is_set():
        try:
            if not indexed:
                db.todos.create_index([("reminder.state", 1), ("reminder.next_attempt_at", 1)])
                indexed = True
            deliver_due(db, None, send_event, stop=stop)
        except PyMongoError:
            logger.warning("Reminder database unavailable. Retrying next scan.")
        stop.wait(30)
