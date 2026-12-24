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

from mcp_tools.events import _now, active_subscription, pomodoro_completed_event, reminder_due_event, todo_due_event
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
        "due_at": due_at,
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
            return {"reminder": {**previous, "due_at": due}}

    if item.get("status") == "done":
        raise ToolError("Reopen the task before scheduling a reminder.")
    alert = reminder_time(due, minutes, fixed)
    reminder = schedule_reminder(db, user_id, alert, due, minutes, item)
    if reminder is previous:
        return {"reminder": {**previous, "due_at": due}} if stored_time(previous.get("due_at")) != due else {}
    return {"remind_at": alert, "reminder": reminder}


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
        link = account_db.account_identities.find_one({"account_id": account, "discord_user_id": owner})
        if link and link.get("discord_link_state") == "migrating":
            raise RuntimeError("Account maintenance.")
        if link and link.get("discord_link_state") != "active" and account_db.mcp_todo_imports.find_one({"_id": account, "state": "migrating"}):
            raise RuntimeError("Account import needs recovery.")
        if not link or link.get("discord_link_state") != "active":
            return None
    elif not isinstance(owner, ObjectId):
        return None
    else:
        link = account_db.account_identities.find_one({"account_id": owner, "discord_user_id": {"$exists": True}})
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
            {
                "reminder.state": "pending", "reminder.next_attempt_at": {"$lte": cutoff},
                "reminder": {"$type": "object", "$not": {"$type": "array"}},
                "reminder.event_id": {"$type": "string", "$not": {"$type": "array"}},
                "reminder.generation": {"$type": "string", "$not": {"$type": "array"}},
                "reminder.subscription_id": {"$type": "string", "$not": {"$type": "array"}},
                "reminder.attempts": {"$type": ["int", "long"], "$not": {"$type": "array"}, "$gte": 0},
                **({
                    "reminder.account_id": {"$type": "objectId", "$not": {"$type": "array"}},
                    "reminder.discord_user_id": {"$type": ["int", "long"], "$not": {"$type": "array"}},
                } if accounts_db is not None else {
                    "reminder.account_id": {"$exists": False},
                    "reminder.discord_user_id": {"$exists": False},
                }),
            },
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
                (db if accounts_db is None else accounts_db).mcp_subscriptions.delete_one({
                    "_id": owner, "subscription_id": subscription["_id"],
                    "generation": subscription["generation"],
                })
    if failed:
        logger.warning("Reminder deliveries failed permanently: %d", failed)
    return attempted


def deliver_standalone(
    db: Database, now: datetime | None, send: Callable[[dict, dict], int],
    *, stop: Event | None = None,
) -> int:
    # Imported here because management reuses time parsing from this module.
    from mcp_tools.standalone_reminders import (
        active_reminder_subscription, next_occurrence, occurrence, resumed_changes,
    )

    attempted = failed = 0
    cutoff = now or _now()
    for _ in range(50):
        if stop and stop.is_set():
            break
        started = now or _now()
        item = db.mcp_reminders.find_one_and_update(
            {"$or": [
                {"status": "active", "delivery.state": "pending",
                 "delivery.next_attempt_at": {"$lte": cutoff}},
                {"status": "paused", "paused_until": {"$type": "date", "$lte": cutoff},
                 "delivery.next_attempt_at": {"$lte": cutoff}},
            ]},
            {"$set": {"delivery.claim_token": uuid4().hex,
                      "delivery.next_attempt_at": started + timedelta(seconds=60)}},
            sort=[("delivery.next_attempt_at", 1)], return_document=ReturnDocument.AFTER,
        )
        if not item:
            break
        delivery = item["delivery"]
        claim = {
            "_id": item["_id"], "owner": item["owner"], "revision": item["revision"],
            "status": item["status"], "delivery.event_id": delivery["event_id"],
            "delivery.claim_token": delivery["claim_token"],
        }
        try:
            current = db.mcp_reminders.find_one(claim)
            if not current:
                continue
            stamp = now or _now()
            expiry = current["schedule"].get("expires_at")
            if expiry and parse_time(expiry) <= stamp:
                db.mcp_reminders.update_one(claim, {"$set": {
                    "status": "expired", "next_occurrence": None,
                    "delivery.state": "cancelled", "delivery.claim_token": None,
                }})
                continue
            if item["status"] == "paused":
                changes = resumed_changes(db, current, stamp)
                db.mcp_reminders.update_one(claim, {"$set": changes})
                continue
            subscription = active_reminder_subscription(db, current["owner"], stamp)
            if not subscription or (subscription["_id"], subscription["generation"]) != (
                delivery["subscription_id"], delivery["generation"]
            ):
                db.mcp_reminders.update_one(claim, {"$set": {
                    "status": "cancelled", "delivery.state": "cancelled",
                }})
                continue
            scheduled = stored_time(current["next_occurrence"])
            if current["schedule"].get("cron") and delivery["attempts"] == 0 and scheduled < stamp - timedelta(seconds=60):
                future = next_occurrence(current["schedule"], stamp)
                changes = (
                    {"next_occurrence": future, "delivery": occurrence(subscription, future)}
                    if future else {"status": "expired", "next_occurrence": None, "delivery.state": "cancelled"}
                )
                db.mcp_reminders.update_one(claim, {"$set": changes})
                continue
            if delivery["attempts"] > len(RETRY_DELAYS):
                db.mcp_reminders.update_one(claim, {"$set": {"status": "failed", "delivery.state": "failed"}})
                failed += 1
                continue
            ready = db.mcp_reminders.find_one_and_update(
                {
                    **{key: value for key, value in claim.items() if key != "revision"},
                    "delivery.state": "pending", "delivery.next_attempt_at": {"$gt": now or _now()},
                },
                {"$inc": {"delivery.attempts": 1}},
            )
            if not ready:
                continue
        except (PyMongoError, InvalidToken, RuntimeError, ValueError):
            logger.warning("Standalone reminder verification unavailable. Deferring delivery.")
            continue
        except ToolError:
            db.mcp_reminders.update_one(claim, {"$set": {"status": "cancelled", "delivery.state": "cancelled"}})
            continue
        attempted += 1
        try:
            status = send(subscription, reminder_due_event(ready))
        except OSError:
            status = 503
        except ValueError:
            status = 400
        attempt = delivery["attempts"]
        changes = {}
        if 200 <= status < 300:
            if ready["schedule"].get("cron"):
                try:
                    future = next_occurrence(ready["schedule"], now or _now())
                    changes = (
                        {"next_occurrence": future, "delivery": occurrence(subscription, future)}
                        if future else {"status": "expired", "next_occurrence": None, "delivery.state": "accepted"}
                    )
                except ToolError:
                    changes = {"status": "failed", "delivery.state": "failed"}
            else:
                changes = {"status": "delivered", "next_occurrence": None, "delivery.state": "accepted"}
        elif (status in (408, 429) or 500 <= status < 600) and attempt < len(RETRY_DELAYS):
            changes = {"delivery.next_attempt_at": (now or _now()) + timedelta(seconds=RETRY_DELAYS[attempt])}
        else:
            changes = {"status": "failed", "delivery.state": "failed"}
        # Replacing delivery also removes the old lease, so do not $unset its child.
        if "delivery" not in changes:
            changes["delivery.claim_token"] = None
        # A text edit during HTTP must not lose acceptance of this same occurrence.
        outcome = {key: value for key, value in claim.items() if key != "revision"}
        result = db.mcp_reminders.update_one(outcome, {"$set": changes})
        if result.matched_count and changes.get("status") == "failed":
            failed += 1
            if status == 410:
                db.mcp_reminder_subscriptions.delete_one({
                    "_id": ready["owner"], "subscription_id": subscription["_id"],
                    "generation": subscription["generation"],
                })
    if failed:
        logger.warning("Standalone reminder deliveries failed permanently: %d", failed)
    return attempted


def deliver_pomodoros(
    db: Database, now: datetime | None, send: Callable[[dict, dict], int],
    *, stop: Event | None = None,
) -> int:
    from mcp_tools import pomodoro

    cutoff = now or _now()
    due = db.mcp_pomodoros.find({"state": "running", "end_at": {"$lte": cutoff}}).sort("end_at", 1).limit(50)
    for item in due:
        if stop and stop.is_set():
            return 0
        try:
            pomodoro.reconcile(db, item, now or _now())
        except (PyMongoError, ToolError):
            logger.warning("Pomodoro completion unavailable. Retrying next scan.")
    attempted = 0
    for _ in range(50):
        if stop and stop.is_set():
            break
        stamp = now or _now()
        token = uuid4().hex
        item = db.mcp_pomodoros.find_one_and_update(
            {"notifications": {"$elemMatch": {"state": "pending", "next_attempt_at": {"$lte": stamp}}}},
            {"$set": {"notifications.$.claim_token": token,
                      "notifications.$.next_attempt_at": stamp + timedelta(seconds=60)}},
            return_document=ReturnDocument.AFTER,
        )
        if not item:
            break
        notification = next(event for event in item["notifications"] if event.get("claim_token") == token)
        match = {"event_id": notification["event_id"], "state": "pending", "claim_token": token}
        claim = {"_id": item["_id"], "notifications": {"$elemMatch": match}}
        try:
            if not db.mcp_pomodoros.find_one(claim):
                continue
            subscription = pomodoro.active_subscription(db, item["_id"], now or _now(), name="pomodoro.completed")
            if not subscription or (subscription["_id"], subscription["generation"]) != (
                notification["subscription_id"], notification["generation"],
            ):
                db.mcp_pomodoros.update_one(claim, {"$set": {
                    "notifications.$.state": "cancelled", "notifications.$.claim_token": None,
                }})
                continue
            attempt = notification["attempts"]
            if attempt > len(RETRY_DELAYS):
                db.mcp_pomodoros.update_one(claim, {"$set": {
                    "notifications.$.state": "failed", "notifications.$.claim_token": None,
                }})
                continue
            ready = db.mcp_pomodoros.find_one_and_update(
                {"_id": item["_id"], "notifications": {"$elemMatch": {
                    **match, "next_attempt_at": {"$gt": now or _now()},
                }}}, {"$inc": {"notifications.$.attempts": 1}},
            )
            if not ready:
                continue
        except (PyMongoError, InvalidToken, RuntimeError, ValueError):
            logger.warning("Pomodoro verification unavailable. Deferring notification.")
            continue
        attempted += 1
        try:
            status = send(subscription, pomodoro_completed_event(notification))
        except OSError:
            status = 503
        except ValueError:
            status = 400
        changes = {"notifications.$.claim_token": None}
        if 200 <= status < 300:
            changes["notifications.$.state"] = "accepted"
        elif (status in (408, 429) or 500 <= status < 600) and attempt < len(RETRY_DELAYS):
            changes["notifications.$.next_attempt_at"] = (now or _now()) + timedelta(seconds=RETRY_DELAYS[attempt])
        else:
            changes["notifications.$.state"] = "failed"
            logger.warning("Pomodoro notification failed permanently.")
        outcome = db.mcp_pomodoros.update_one(claim, {"$set": changes})
        if outcome.matched_count and status == 410:
            db.mcp_pomodoro_subscriptions.delete_one({
                "_id": item["_id"], "subscription_id": subscription["_id"],
                "generation": subscription["generation"],
            })
    return attempted


def run_worker(db: Database, stop: Event, *, discord_db: Database | None = None) -> None:
    todo_indexed = standalone_indexed = pomodoro_indexed = False
    while not stop.is_set():
        try:
            if not todo_indexed:
                db.todos.create_index([("reminder.state", 1), ("reminder.next_attempt_at", 1)])
                todo_indexed = True
            deliver_due(db, None, send_event, stop=stop)
        except PyMongoError:
            logger.warning("Reminder database unavailable. Retrying next scan.")
        if not stop.is_set():
            if discord_db is not None:
                try:
                    deliver_due(discord_db, None, send_event, stop=stop, accounts_db=db)
                except PyMongoError:
                    logger.warning("Shared todo database unavailable. Retrying next scan.")
        if not stop.is_set():
            try:
                if not standalone_indexed:
                    db.mcp_reminders.create_index([("status", 1), ("delivery.next_attempt_at", 1)])
                    db.mcp_reminders.create_index([("status", 1), ("paused_until", 1)])
                    standalone_indexed = True
                deliver_standalone(db, None, send_event, stop=stop)
            except PyMongoError:
                logger.warning("Standalone reminder database unavailable. Retrying next scan.")
        if not stop.is_set():
            try:
                if not pomodoro_indexed:
                    db.mcp_pomodoros.create_index([("state", 1), ("end_at", 1)])
                    db.mcp_pomodoros.create_index([("notifications.state", 1), ("notifications.next_attempt_at", 1)])
                    pomodoro_indexed = True
                deliver_pomodoros(db, None, send_event, stop=stop)
            except PyMongoError:
                logger.warning("Pomodoro database unavailable. Retrying next scan.")
        stop.wait(30)
