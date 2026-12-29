import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from threading import Event
from uuid import uuid4

from bson import ObjectId
from cryptography.fernet import InvalidToken
from fastmcp.exceptions import ToolError
from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import PyMongoError

from mcp_tools import pomodoro, standalone_reminders
from mcp_tools.event_catalog import TODO_MONITOR_REQUEST
from mcp_tools.events import active_subscription, todo_due_event
from mcp_tools.reminder_delivery import (
    RETRY_DELAYS,
    delete_subscription as _delete_subscription,
    retry_delay as _retry_delay,
    send_delivery as _send_event,
)
from mcp_tools.time_utils import parse_time, stored_time, utc_now as _now
from mcp_tools.webhook import send_event
from schemas.todos import TodoDiscordReminder, TodoMonitorReminder
from services.todo_service import get_personal


logger = logging.getLogger(__name__)
MONITOR_FIRST = (
    'No reminder was created or changed because ChatGPT is not monitoring todo reminders in this chat. '
    'Tell the user notifications are not active and offer to enable todo.due monitoring here. '
    'If they agree and you can subscribe to events in this conversation, subscribe to todo.due and retry. '
    f'Otherwise ask the user to say "{TODO_MONITOR_REQUEST}" Then retry. Do not claim it succeeded.'
)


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


def discord_dm_reminder(due_at: datetime, minutes: int | None, delivery: str) -> dict:
    return TodoDiscordReminder(
        reminder_delivery=delivery,
        remind_before_minutes=minutes,
        due_at=due_at,
    ).model_dump()


def schedule_reminder(
    db: Database,
    user_id: ObjectId,
    remind_at: datetime,
    due_at: datetime | None,
    minutes: int | None,
    item: dict | None = None,
    *,
    discord_fallback: bool = False,
) -> dict:
    now = _now()
    validate_reminder(remind_at, due_at, now)
    try:
        subscription = active_subscription(db, user_id, now)
    except (RuntimeError, ValueError, InvalidToken):
        if not discord_fallback:
            raise
        subscription = None
    if subscription is None:
        if discord_fallback:
            return discord_dm_reminder(due_at, minutes, "auto")
        raise ToolError(MONITOR_FIRST)
    previous = item.get("reminder") if item else None
    if isinstance(previous, dict) and previous.get("state") != "pending":
        previous = None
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
    return TodoMonitorReminder(
        subscription_id=subscription["_id"],
        generation=subscription["generation"],
        event_id=uuid4().hex,
        next_attempt_at=remind_at,
        remind_before_minutes=minutes,
        due_at=due_at,
    ).model_dump()


def reminder_changes(
    db: Database,
    user_id: ObjectId,
    item: dict,
    due: datetime | None,
    minutes: int | None,
    fixed: str | None,
    *,
    discord_fallback: bool = False,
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
            return {"reminder": {**previous, "due_at": due}}

    if item.get("status") == "done":
        raise ToolError("Reopen the task before scheduling a reminder.")
    alert = reminder_time(due, minutes, fixed)
    reminder = schedule_reminder(
        db, user_id, alert, due, minutes, item, discord_fallback=discord_fallback,
    )
    if reminder is previous:
        return {"reminder": {**previous, "due_at": due}} if stored_time(previous.get("due_at")) != due else {}
    return {"remind_at": alert, "reminder": reminder}


def _due_todo_query(cutoff: datetime, accounts_db: Database | None) -> dict:
    ownership = (
        {
            "reminder.account_id": {"$type": "objectId", "$not": {"$type": "array"}},
            "reminder.discord_user_id": {"$type": ["int", "long"], "$not": {"$type": "array"}},
        }
        if accounts_db is not None
        else {
            "reminder.account_id": {"$exists": False},
            "reminder.discord_user_id": {"$exists": False},
        }
    )
    return {
        "reminder.state": "pending", "reminder.next_attempt_at": {"$lte": cutoff},
        "reminder": {"$type": "object", "$not": {"$type": "array"}},
        "reminder.event_id": {"$type": "string", "$not": {"$type": "array"}},
        "reminder.generation": {"$type": "string", "$not": {"$type": "array"}},
        "reminder.subscription_id": {"$type": "string", "$not": {"$type": "array"}},
        "reminder.attempts": {"$type": ["int", "long"], "$not": {"$type": "array"}, "$gte": 0},
        **ownership,
    }


def _delivery_target(db: Database, item: dict, now: datetime | None, accounts_db: Database | None = None) -> tuple[ObjectId, dict, dict] | None:
    reminder = item["reminder"]
    if not isinstance(item.get("list_id"), ObjectId):
        return None
    parent = db.todo_lists.find_one({"_id": item["list_id"], "scope": "personal"})
    if not parent:
        return None
    owner = parent["user_id"]
    account_db = db if accounts_db is None else accounts_db
    account = owner
    if accounts_db is not None:
        account = reminder.get("account_id")
        if not isinstance(account, ObjectId) or not isinstance(owner, int) or reminder.get("discord_user_id") != owner:
            return None
        link = account_db.identities.find_one({"account_id": account, "discord_user_id": owner})
        if link and link.get("discord_link_state") == "migrating":
            raise RuntimeError("Account maintenance.")
        if link and link.get("discord_link_state") != "active" and account_db.mcp_todo_imports.find_one({"_id": account, "state": "migrating"}):
            raise RuntimeError("Account import needs recovery.")
        if not link or link.get("discord_link_state") != "active":
            return None
    elif not isinstance(owner, ObjectId):
        return None
    else:
        link = account_db.identities.find_one({"account_id": owner, "discord_user_id": {"$exists": True}})
        if link and link.get("discord_link_state") == "migrating":
            raise RuntimeError("Account maintenance.")
        if link and account_db.mcp_todo_imports.find_one({"_id": owner, "state": "migrating"}):
            raise RuntimeError("Account import needs recovery.")
        if link and link.get("discord_link_state") == "active":
            return None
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
    if reminder.get("due_at") and stored_time(reminder["due_at"]) != due:
        return None
    subscription = active_subscription(account_db, account, now or _now())
    if (
        not subscription
        or subscription["_id"] != reminder["subscription_id"]
        or subscription["generation"] != reminder["generation"]
    ):
        return None
    # A list can disappear independently of the todo during authorization.
    if not db.todo_lists.find_one({"_id": current["list_id"], "user_id": owner, "scope": "personal"}):
        return None
    return account, subscription, current


def deliver_due(
    db: Database,
    now: datetime | None,
    send: Callable[[dict, dict], int],
    *,
    stop: Event | None = None,
    accounts_db: Database | None = None,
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
            _due_todo_query(cutoff, accounts_db),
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
            target = _delivery_target(db, item, now, accounts_db)
        except (PyMongoError, InvalidToken, RuntimeError, ValueError) as exc:
            logger.warning("Reminder verification unavailable category=%s; deferring delivery", type(exc).__name__)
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
        status = _send_event(send, subscription, lambda: event)
        attempt = reminder["attempts"]
        delay = _retry_delay(status, attempt)
        if 200 <= status < 300:
            changes = {"reminder.state": "accepted"}
        elif delay is not None:
            changes = {"reminder.next_attempt_at": (now or _now()) + delay}
        else:
            changes = {"reminder.state": "failed"}
        result = db.todos.update_one(claim, {"$set": changes, "$unset": {"reminder.claim_token": ""}})
        if result.matched_count and changes.get("reminder.state") == "failed":
            failed += 1
            logger.warning("Reminder delivery failed status=%d attempt=%d", status, attempt + 1)
            if status == 410:
                _delete_subscription(
                    (db if accounts_db is None else accounts_db).mcp_subscriptions, owner, subscription,
                )
    if failed:
        logger.warning("Reminder deliveries failed permanently: %d", failed)
    return attempted


def deliver_standalone(
    db: Database, now: datetime | None, send: Callable[[dict, dict], int],
    *, stop: Event | None = None,
) -> int:
    return standalone_reminders.deliver_standalone(db, now, send, stop=stop, now_fn=_now)


def deliver_pomodoros(
    db: Database, now: datetime | None, send: Callable[[dict, dict], int],
    *, stop: Event | None = None,
) -> int:
    return pomodoro.deliver_pomodoros(db, now, send, stop=stop, now_fn=_now)


def _run_stream(
    indexed: bool,
    ensure_index: Callable[[], None] | None,
    scan: Callable[[], None],
    unavailable: str,
) -> bool:
    try:
        if not indexed and ensure_index is not None:
            ensure_index()
            indexed = True
        scan()
    except PyMongoError as exc:
        logger.warning("%s category=%s; retrying next scan", unavailable, type(exc).__name__)
    return indexed


def run_worker(db: Database, stop: Event, *, discord_db: Database | None = None) -> None:
    def ensure_todo_indexes():
        db.todos.create_index([("reminder.state", 1), ("reminder.next_attempt_at", 1)])

    def ensure_standalone_indexes():
        db.mcp_reminders.create_index([("status", 1), ("delivery.next_attempt_at", 1)])
        db.mcp_reminders.create_index([("status", 1), ("paused_until", 1)])

    def ensure_pomodoro_indexes():
        db.mcp_pomodoros.create_index([("state", 1), ("end_at", 1)])
        db.mcp_pomodoros.create_index([("notifications.state", 1), ("notifications.next_attempt_at", 1)])

    todo_indexed = standalone_indexed = pomodoro_indexed = False
    while not stop.is_set():
        todo_indexed = _run_stream(
            todo_indexed, ensure_todo_indexes,
            lambda: deliver_due(db, None, send_event, stop=stop),
            "Reminder database unavailable",
        )
        if not stop.is_set() and discord_db is not None:
            _run_stream(
                True, None,
                lambda: deliver_due(discord_db, None, send_event, stop=stop, accounts_db=db),
                "Shared todo database unavailable",
            )
        if not stop.is_set():
            standalone_indexed = _run_stream(
                standalone_indexed, ensure_standalone_indexes,
                lambda: deliver_standalone(db, None, send_event, stop=stop),
                "Standalone reminder database unavailable",
            )
        if not stop.is_set():
            pomodoro_indexed = _run_stream(
                pomodoro_indexed, ensure_pomodoro_indexes,
                lambda: deliver_pomodoros(db, None, send_event, stop=stop),
                "Pomodoro database unavailable",
            )
        stop.wait(30)
