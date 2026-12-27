import logging
import re
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime, timedelta
from threading import Event
from typing import Annotated, Literal
from uuid import uuid4

from bson import ObjectId
from cryptography.fernet import InvalidToken
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field
from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError, PyMongoError

from mcp_tools import reminder_jobs
from mcp_tools.account import todo_account
from mcp_tools.auth import Identity
from mcp_tools.common import (
    CREATE,
    DESTRUCTIVE,
    Confirm,
    Description,
    Limit,
    Offset,
    OptionalDescription,
    OptionalTitle,
    READ,
    ReminderId,
    RequestId,
    Revision,
    Title,
    UPDATE,
)
from mcp_tools.events import active_reminder_subscription, reminder_due_event
from mcp_tools.reminder_delivery import (
    RETRY_DELAYS,
    delete_subscription,
    retry_delay,
    send_delivery,
)
from mcp_tools.standalone_schedule import (
    merged_schedule as _merged_schedule,
    next_occurrence,
    occurrence,
    public_reminder,
    schedule_values,
)
from mcp_tools.time_utils import parse_time, stored_time, utc_now as _now
from schemas.reminders import (
    BulkResumeResult,
    ChangedCount,
    DeletedReminder,
    Reminder,
    ReminderPage,
    ReminderSchedule,
    StandaloneReminderDelivery,
    StandaloneReminderDocument,
    StandaloneReminderRequest,
)
from schemas.settings import Settings
from services.todo_service import _check_text
from services.timezone_settings import normalize_timezone


logger = logging.getLogger(__name__)


ReminderStatusFilter = Annotated[
    Literal["all", "active", "paused", "delivered", "expired", "failed", "cancelled"],
    Field(description="Filter reminders by status, or use all."),
]
_REMIND_AT_DESCRIPTION = "Offset-aware ISO 8601 timestamp for a one-time reminder."
RemindAt = Annotated[
    str, Field(description=_REMIND_AT_DESCRIPTION),
]
OptionalRemindAt = Annotated[RemindAt | None, Field(description=_REMIND_AT_DESCRIPTION)]
_CRON_DESCRIPTION = "Five-field cron expression, paired with an IANA timezone."
Cron = Annotated[
    str, Field(description=_CRON_DESCRIPTION),
]
OptionalCron = Annotated[Cron | None, Field(description=_CRON_DESCRIPTION)]
_TIMEZONE_DESCRIPTION = "IANA timezone name, such as Europe/Ljubljana."
Timezone = Annotated[
    str, Field(description=_TIMEZONE_DESCRIPTION),
]
OptionalTimezone = Annotated[Timezone | None, Field(description=_TIMEZONE_DESCRIPTION)]
_EXPIRES_AT_DESCRIPTION = (
    "Optional offset-aware ISO 8601 cutoff; occurrences at or after it are excluded. "
    "Use an empty string on update to clear."
)
ExpiresAt = Annotated[
    str,
    Field(description=_EXPIRES_AT_DESCRIPTION),
]
OptionalExpiresAt = Annotated[ExpiresAt | None, Field(description=_EXPIRES_AT_DESCRIPTION)]
_UNTIL_DESCRIPTION = "Optional future offset-aware ISO 8601 pause end; omit to pause indefinitely."
Until = Annotated[
    str,
    Field(description=_UNTIL_DESCRIPTION),
]
OptionalUntil = Annotated[Until | None, Field(description=_UNTIL_DESCRIPTION)]
_SORT_DESCRIPTION = "Sort reminders by creation time, oldest first or newest first."
ReminderSort = Annotated[
    Literal["ascending", "descending"],
    Field(description=_SORT_DESCRIPTION),
]
SearchQuery = Annotated[
    str,
    Field(
        max_length=100,
        description="Case-insensitive text filter across title, description, schedule and ID.",
    ),
]
OptionalSearchQuery = Annotated[
    SearchQuery | None,
    Field(description="Optional search filter."),
]


def owned_reminder(db: Database, owner: ObjectId | None, reminder_id: str) -> dict:
    item = None
    if owner is not None and ObjectId.is_valid(reminder_id):
        item = db.mcp_reminders.find_one({"_id": ObjectId(reminder_id), "owner": owner})
    if item is None:
        raise ToolError("Reminder not found.")
    return item


def require_subscription(db: Database, owner: ObjectId, now: datetime) -> dict:
    subscription = active_reminder_subscription(db, owner, now)
    if subscription is None:
        raise ToolError(
            "No reminder was created or changed because ChatGPT is not monitoring standalone reminders in this chat. "
            "Tell the user notifications are not active and offer to enable reminder.due monitoring here. "
            "If they agree and you can subscribe to events in this conversation, subscribe to reminder.due and retry. "
            'Otherwise ask the user to say "Monitor my standalone reminders in this chat", then retry. '
            "Do not claim it succeeded."
        )
    return subscription


LINKED_DISCORD_NOTE = (
    "This notification will arrive on the user's Discord as a direct message (DM), not in ChatGPT. Tell the user "
    "it will arrive on Discord. Standalone reminders for Discord-linked accounts are delivered through Discord only. "
    'To configure ChatGPT to report reminders here instead, the user can enable todo.due monitoring by saying '
    '"Monitor my todo reminders in this chat", then use a todo reminder with reminder_delivery="chatgpt".'
)


def conditional_change(db: Database, item: dict, changes: dict) -> dict:
    if all(item.get(key) == value for key, value in changes.items()):
        return item
    query = {
        "_id": item["_id"], "owner": item["owner"], "revision": item["revision"],
        "delivery.event_id": item["delivery"]["event_id"], "delivery.state": item["delivery"]["state"],
    }
    updated = db.mcp_reminders.find_one_and_update(
        query, {"$set": changes, "$inc": {"revision": 1}}, return_document=ReturnDocument.AFTER,
    )
    if updated is None:
        raise ToolError("Reminder changed. Refresh and retry.")
    return updated


def resumed_changes(db: Database, item: dict, now: datetime) -> dict:
    ended = stored_time(item.get("paused_until"))
    cutoff = ended if ended and ended <= now else now
    when = next_occurrence(item["schedule"], cutoff)
    if when and item["schedule"].get("cron") and when < now - timedelta(seconds=60):
        when = next_occurrence(item["schedule"], now)
    if when is None:
        return {
            "status": "expired", "next_occurrence": None, "paused_until": None,
            "delivery": {**item["delivery"], "event_id": uuid4().hex, "state": "cancelled",
                         "claim_token": None},
        }
    subscription = require_subscription(db, item["owner"], now)
    if (subscription["_id"], subscription["generation"]) != (
        item["delivery"]["subscription_id"], item["delivery"]["generation"]
    ):
        raise ToolError("Monitoring changed. Create a new reminder in this chat.")
    return {"status": "active", "next_occurrence": when, "paused_until": None,
            "delivery": occurrence(subscription, when)}


def _pause_reminder(db: Database, item: dict, until: str | None) -> dict:
    when = parse_time(until) if until else None
    if when and when <= _now():
        raise ToolError("Choose a future pause end.")
    if item["status"] not in ("active", "paused"):
        return item
    if item["status"] == "paused" and stored_time(item.get("paused_until")) == when:
        return item
    delivery = {
        **item["delivery"], "event_id": uuid4().hex, "state": "paused", "claim_token": None,
    }
    if when:
        delivery["next_attempt_at"] = when
    return conditional_change(db, item, {"status": "paused", "paused_until": when, "delivery": delivery})


def _due_standalone_query(cutoff: datetime) -> dict:
    return {"$or": [
        {"status": "active", "delivery.state": "pending",
         "delivery.next_attempt_at": {"$lte": cutoff}},
        {"status": "paused", "paused_until": {"$type": "date", "$lte": cutoff},
         "delivery.next_attempt_at": {"$lte": cutoff}},
    ]}


def deliver_standalone(
    db: Database, now: datetime | None, send: Callable[[dict, dict], int],
    *, stop: Event | None = None, now_fn: Callable[[], datetime] | None = None,
) -> int:
    clock = now_fn or _now
    attempted = failed = 0
    cutoff = now or clock()
    for _ in range(50):
        if stop and stop.is_set():
            break
        started = now or clock()
        item = db.mcp_reminders.find_one_and_update(
            _due_standalone_query(cutoff),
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
            stamp = now or clock()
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
                    "delivery.state": "pending", "delivery.next_attempt_at": {"$gt": now or clock()},
                },
                {"$inc": {"delivery.attempts": 1}},
            )
            if not ready:
                continue
        except (PyMongoError, InvalidToken, RuntimeError, ValueError) as exc:
            logger.warning("Standalone reminder verification unavailable category=%s; deferring delivery", type(exc).__name__)
            continue
        except ToolError:
            db.mcp_reminders.update_one(claim, {"$set": {"status": "cancelled", "delivery.state": "cancelled"}})
            continue
        attempted += 1
        status = send_delivery(send, subscription, lambda: reminder_due_event(ready))
        attempt = delivery["attempts"]
        delay = retry_delay(status, attempt)
        changes = {}
        if 200 <= status < 300:
            if ready["schedule"].get("cron"):
                try:
                    future = next_occurrence(ready["schedule"], now or clock())
                    changes = (
                        {"next_occurrence": future, "delivery": occurrence(subscription, future)}
                        if future else {"status": "expired", "next_occurrence": None, "delivery.state": "accepted"}
                    )
                except ToolError:
                    changes = {"status": "failed", "delivery.state": "failed"}
            else:
                changes = {"status": "delivered", "next_occurrence": None, "delivery.state": "accepted"}
        elif delay is not None:
            changes = {"delivery.next_attempt_at": (now or clock()) + delay}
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
            logger.warning("Standalone reminder delivery failed status=%d attempt=%d", status, attempt + 1)
            if status == 410:
                delete_subscription(db.mcp_reminder_subscriptions, ready["owner"], subscription)
    if failed:
        logger.warning("Standalone reminder deliveries failed permanently: %d", failed)
    return attempted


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
    settings = Settings(timezone=raw if isinstance(raw, str) else None)
    return normalize_timezone(settings.timezone) if settings.timezone else None


def _merged_reminder_schedule(
    current: dict,
    remind_at: str | None,
    cron: str | None,
    timezone: str | None,
    expires_at: str | None,
    default_timezone: str | None,
) -> dict:
    effective_timezone = timezone
    if (
        remind_at is None
        and cron is not None
        and timezone is None
        and (current.get("cron") is None or not current.get("timezone"))
    ):
        effective_timezone = default_timezone
    return _merged_schedule(
        current,
        remind_at,
        cron,
        effective_timezone,
        expires_at,
    )


def _duplicate_standalone(
    db: Database,
    item: dict,
    request_id: str,
    now: datetime,
) -> Reminder:
    source_id = str(item["_id"])
    existing = db.mcp_reminders.find_one({
        "owner": item["owner"],
        "request_id": request_id,
    })
    if existing is not None:
        if existing.get("duplicate_of") == source_id:
            return public_reminder(existing)
        raise ToolError("This request_id is already used for a different reminder.")
    schedule = ReminderSchedule.from_document(item["schedule"])
    paused_until = stored_time(item.get("paused_until"))
    paused = item["status"] == "paused" and (
        paused_until is None or paused_until > now
    )
    if not paused:
        paused_until = None
    next_start = paused_until if paused and paused_until else now
    when = next_occurrence(schedule, next_start)
    if when is None:
        raise ToolError("Choose a future reminder time before expiration.")
    subscription = require_subscription(db, item["owner"], now)
    delivery = StandaloneReminderDelivery.model_validate(
        occurrence(subscription, when)
    )
    if paused:
        delivery.state = "paused"
        if paused_until is not None:
            delivery.next_attempt_at = paused_until
    request = StandaloneReminderRequest(
        owner=item["owner"],
        request_id=request_id,
        title=item["title"],
        description=item.get("description"),
        schedule=schedule,
        duplicate_of=source_id,
    )
    duplicate = StandaloneReminderDocument(
        owner=item["owner"],
        request_id=request_id,
        title=item["title"],
        description=item.get("description"),
        schedule=schedule,
        request=request,
        status="paused" if paused else "active",
        next_occurrence=when,
        paused_until=paused_until,
        delivery=delivery,
        duplicate_of=source_id,
    ).to_document()
    try:
        db.mcp_reminders.insert_one(duplicate)
    except DuplicateKeyError:
        existing = db.mcp_reminders.find_one({
            "owner": item["owner"],
            "request_id": request_id,
        })
        if existing is not None and existing.get("duplicate_of") == source_id:
            return public_reminder(existing)
        raise ToolError("This request_id is already used for a different reminder.") from None
    return public_reminder(duplicate)


def register_reminder_tools(
    mcp: FastMCP, db: Database, current_identity: Callable[[], Identity],
    *, discord_db: Database | None = None,
) -> None:
    @contextmanager
    def account(*, write=False, create=False):
        def ensure_index():
            if create:
                db.mcp_reminders.create_index([("owner", 1), ("request_id", 1)], unique=True)

        with todo_account(
            current_identity, db, discord_db, write=write, create=create,
            unavailable="Reminder database unavailable.", before=ensure_index,
        ) as resolved:
            yield resolved

    @mcp.tool(title="Create Reminder", annotations=CREATE)
    def create_reminder(
        title: Title,
        request_id: RequestId,
        remind_at: OptionalRemindAt = None,
        description: OptionalDescription = None,
        cron: OptionalCron = None, timezone: OptionalTimezone = None,
        expires_at: OptionalExpiresAt = None,
    ) -> Reminder:
        """Create a personal reminder using remind_at (offset-aware ISO) or five-field cron
        with an IANA timezone. Clarify ambiguous times before calling. Return the interpreted
        schedule for the user to check. expires_at excludes occurrences at or after that time.
        Linked Discord accounts schedule a Discord DM reminder; otherwise an active reminder.due
        subscription is required in this chat. If monitoring is missing, nothing is created; tell
        the user notifications are not active, offer to enable reminder.due in this chat, and retry once
        subscribed. When the result has notification_note, relay it to the user. Generate a fresh UUID request_id
        and reuse it only for retries.
        Title and description together allow 800 characters.
        """
        title = title.strip()
        description = (description or "").strip() or None
        with account(write=True, create=True) as (storage_db, owner_key, account_id):
            _check_text(title, description)
            default_timezone = None
            if remind_at is None and cron is not None and timezone is None:
                default_timezone = _saved_timezone(storage_db, owner_key, account_id)
            schedule = schedule_values(
                remind_at,
                cron,
                default_timezone if timezone is None else timezone,
                expires_at,
            )
            now = _now()
            if isinstance(owner_key, int):
                reminder = reminder_jobs.create_discord_reminder(
                    storage_db,
                    owner_key,
                    account_id,
                    title=title,
                    description=description,
                    schedule=schedule,
                    request_id=request_id,
                    now=now,
                )
                return reminder.model_copy(update={"notification_note": LINKED_DISCORD_NOTE})
            owner = owner_key
            schedule_model = ReminderSchedule.from_document(schedule)
            request_model = StandaloneReminderRequest(
                owner=owner,
                request_id=request_id,
                title=title,
                description=description,
                schedule=schedule_model,
            )
            request = request_model.to_document()
            existing = storage_db.mcp_reminders.find_one({"owner": owner, "request_id": request_id})
            if existing:
                if existing["request"] == request:
                    return public_reminder(existing)
                raise ToolError("This request_id is already used for a different reminder.")
            when = next_occurrence(schedule, now)
            if when is None:
                raise ToolError("Choose a future reminder time before expiration.")
            subscription = require_subscription(storage_db, owner, now)
            item = StandaloneReminderDocument(
                owner=owner,
                request_id=request_id,
                title=title,
                description=description,
                schedule=schedule_model,
                request=request_model,
                next_occurrence=when,
                delivery=StandaloneReminderDelivery.model_validate(
                    occurrence(subscription, when)
                ),
            ).to_document()
            try:
                storage_db.mcp_reminders.insert_one(item)
            except DuplicateKeyError:
                existing = storage_db.mcp_reminders.find_one({"owner": owner, "request_id": request_id})
                if existing and existing["request"] == request:
                    return public_reminder(existing)
                raise ToolError("This request_id is already used for a different reminder.") from None
            return public_reminder(item)

    @mcp.tool(title="List Reminders", annotations=READ)
    def list_reminders(
        status: ReminderStatusFilter = "all",
        limit: Limit = 50,
        offset: Offset = 0,
        query: OptionalSearchQuery = None,
        sort: ReminderSort = "descending",
    ) -> ReminderPage:
        """List personal reminders, newest first by default. Filter by status or search text,
        choose ascending or descending creation order, and increase offset to page.
        """
        with account() as (storage_db, owner_key, account_id):
            if owner_key is None:
                return ReminderPage(items=[], has_more=False)
            if isinstance(owner_key, int):
                return reminder_jobs.list_discord_reminders(
                    storage_db,
                    owner_key,
                    status=status,
                    query=query,
                    sort=sort,
                    limit=limit,
                    offset=offset,
                    now=_now(),
                )
            mongo_query = {"owner": owner_key}
            if status != "all":
                mongo_query["status"] = status
            search = (query or "").strip()
            if search:
                pattern = {"$regex": re.escape(search), "$options": "i"}
                clauses = [
                    {"title": pattern},
                    {"description": pattern},
                    {"schedule.remind_at": pattern},
                    {"schedule.cron": pattern},
                    {"schedule.timezone": pattern},
                    {"schedule.expires_at": pattern},
                ]
                if ObjectId.is_valid(search):
                    clauses.append({"_id": ObjectId(search)})
                mongo_query["$or"] = clauses
            direction = 1 if sort == "ascending" else -1
            items = list(
                storage_db.mcp_reminders.find(mongo_query)
                .sort("_id", direction)
                .skip(offset)
                .limit(limit + 1)
            )
            return ReminderPage(
                items=[public_reminder(item) for item in items[:limit]],
                has_more=len(items) > limit,
            )

    @mcp.tool(title="Get Reminder", annotations=READ)
    def get_reminder(reminder_id: ReminderId) -> Reminder:
        """Get a personal reminder by ID, including its interpreted schedule."""
        with account() as (storage_db, owner_key, account_id):
            if isinstance(owner_key, int):
                return reminder_jobs.get_discord_reminder(
                    storage_db, owner_key, reminder_id, _now(),
                )
            return public_reminder(owned_reminder(storage_db, owner_key, reminder_id))

    @mcp.tool(title="Update Reminder", annotations=UPDATE)
    def update_reminder(
        reminder_id: ReminderId, title: OptionalTitle = None, description: OptionalDescription = None,
        remind_at: OptionalRemindAt = None,
        cron: OptionalCron = None, timezone: OptionalTimezone = None,
        expires_at: OptionalExpiresAt = None,
    ) -> Reminder:
        """Edit a personal reminder. Omit unchanged fields. An empty description clears it.
        Set remind_at to a future offset-aware ISO timestamp to replace the schedule.
        Changing the schedule requires an active reminder.due subscription in this chat unless
        the account uses Discord DMs. If monitoring is missing, nothing is changed; tell the
        user notifications are not active, offer to enable reminder.due in this chat, and retry once
        subscribed. When the result has notification_note, relay it to the user.
        """
        schedule_input = any(
            value is not None
            for value in (remind_at, cron, timezone, expires_at)
        )
        with account(write=True) as (storage_db, owner_key, account_id):
            default_timezone = (
                _saved_timezone(storage_db, owner_key, account_id)
                if schedule_input
                else None
            )
            if isinstance(owner_key, int):
                reminder = reminder_jobs.update_discord_reminder(
                    storage_db,
                    owner_key,
                    reminder_id,
                    title=title,
                    description=description,
                    remind_at=remind_at,
                    cron=cron,
                    timezone=timezone,
                    expires_at=expires_at,
                    default_timezone=default_timezone,
                    now=_now(),
                )
                return reminder.model_copy(update={"notification_note": LINKED_DISCORD_NOTE})
            item = owned_reminder(storage_db, owner_key, reminder_id)
            changes = {}
            if title is not None:
                changes["title"] = title.strip()
            if description is not None:
                changes["description"] = description.strip() or None
            _check_text(changes.get("title", item["title"]), changes.get("description", item["description"]))
            schedule = _merged_reminder_schedule(
                item["schedule"],
                remind_at,
                cron,
                timezone,
                expires_at,
                default_timezone,
            )
            if schedule != item["schedule"]:
                now = _now()
                when = next_occurrence(schedule, now)
                if when is None:
                    raise ToolError("Choose a future reminder time before expiration.")
                subscription = require_subscription(storage_db, owner_key, now)
                if subscription["_id"] != item["delivery"]["subscription_id"] or subscription["generation"] != item["delivery"]["generation"]:
                    raise ToolError("Monitoring changed. Create a new reminder in this chat.")
                delivery = occurrence(subscription, when)
                status = "active"
                if item["status"] == "paused":
                    status = "paused"
                    delivery["state"] = "paused"
                    if item.get("paused_until"):
                        delivery["next_attempt_at"] = item["paused_until"]
                changes.update(schedule=schedule, next_occurrence=when, delivery=delivery, status=status)
            return public_reminder(conditional_change(storage_db, item, changes))

    @mcp.tool(title="Delete Reminder", annotations=DESTRUCTIVE)
    def delete_reminder(
        reminder_id: ReminderId, revision: Revision, confirm: Confirm = False,
    ) -> DeletedReminder:
        """Permanently delete a personal reminder. Show it and ask for confirmation first.
        Pass its revision and confirm=true only after explicit user confirmation.
        """
        with account(write=True) as (storage_db, owner_key, account_id):
            if isinstance(owner_key, int):
                return reminder_jobs.delete_discord_reminder(
                    storage_db,
                    owner_key,
                    reminder_id,
                    revision=revision,
                    confirm=confirm,
                )
            item = owned_reminder(storage_db, owner_key, reminder_id)
            if not confirm:
                raise ToolError("Confirm permanent deletion of this specific reminder first.")
            if revision != item["revision"]:
                raise ToolError("Reminder changed. Refresh and confirm deletion again.")
            result = storage_db.mcp_reminders.delete_one({
                "_id": item["_id"], "owner": owner_key, "revision": revision,
            })
            if not result.deleted_count:
                raise ToolError("Reminder changed. Refresh and confirm deletion again.")
            return DeletedReminder(deleted_id=reminder_id)

    @mcp.tool(title="Pause Reminder", annotations=UPDATE)
    def pause_reminder(reminder_id: ReminderId, until: OptionalUntil = None) -> Reminder:
        """Pause one reminder indefinitely or until a future offset-aware ISO timestamp."""
        with account(write=True) as (storage_db, owner_key, account_id):
            if isinstance(owner_key, int):
                return reminder_jobs.pause_discord_reminder(
                    storage_db,
                    owner_key,
                    reminder_id,
                    until=until,
                    now=_now(),
                )
            return public_reminder(
                _pause_reminder(
                    storage_db,
                    owned_reminder(storage_db, owner_key, reminder_id),
                    until,
                )
            )

    @mcp.tool(title="Resume Reminder", annotations=UPDATE)
    def resume_reminder(reminder_id: ReminderId) -> Reminder:
        """Resume a paused reminder. Skip missed recurring runs. Past one-time reminders expire."""
        with account(write=True) as (storage_db, owner_key, account_id):
            if isinstance(owner_key, int):
                return reminder_jobs.resume_discord_reminder(
                    storage_db,
                    owner_key,
                    reminder_id,
                    now=_now(),
                )
            item = owned_reminder(storage_db, owner_key, reminder_id)
            if item["status"] != "paused":
                return public_reminder(item)
            return public_reminder(
                conditional_change(
                    storage_db,
                    item,
                    resumed_changes(storage_db, item, _now()),
                )
            )

    @mcp.tool(title="Pause All Reminders", annotations=UPDATE)
    def pause_all_reminders(until: OptionalUntil = None) -> ChangedCount:
        """Pause all active personal reminders, optionally until a future ISO time."""
        now = _now()
        if until and parse_time(until) <= now:
            raise ToolError("Choose a future pause end.")
        with account(write=True) as (storage_db, owner_key, account_id):
            if isinstance(owner_key, int):
                return reminder_jobs.pause_all_discord_reminders(
                    storage_db,
                    owner_key,
                    until=until,
                    now=now,
                )
            count = 0
            if owner_key is not None:
                for item in storage_db.mcp_reminders.find({"owner": owner_key, "status": "active"}):
                    _pause_reminder(storage_db, item, until)
                    count += 1
            return ChangedCount(changed_count=count)

    @mcp.tool(title="Resume All Reminders", annotations=UPDATE)
    def resume_all_reminders() -> BulkResumeResult:
        """Resume all paused personal reminders. Skip missed runs.
        Return skipped_count for reminders needing a monitoring change or a refreshed edit.
        """
        with account(write=True) as (storage_db, owner_key, account_id):
            now = _now()
            if isinstance(owner_key, int):
                return reminder_jobs.resume_all_discord_reminders(
                    storage_db,
                    owner_key,
                    now=now,
                )
            count = skipped = 0
            if owner_key is not None:
                for item in storage_db.mcp_reminders.find({"owner": owner_key, "status": "paused"}):
                    try:
                        conditional_change(
                            storage_db,
                            item,
                            resumed_changes(storage_db, item, now),
                        )
                        count += 1
                    except ToolError:
                        skipped += 1
            return BulkResumeResult(changed_count=count, skipped_count=skipped)

    @mcp.tool(title="Duplicate Reminder", annotations=CREATE)
    def duplicate_reminder(reminder_id: ReminderId, request_id: RequestId) -> Reminder:
        """Duplicate a personal reminder with its message, schedule and expiry.
        Generate a fresh request_id per duplicate and reuse it only for identical retries.
        """
        now = _now()
        with account(write=True) as (storage_db, owner_key, account_id):
            if isinstance(owner_key, int):
                reminder = reminder_jobs.duplicate_discord_reminder(
                    storage_db,
                    owner_key,
                    account_id,
                    reminder_id,
                    request_id,
                    now,
                )
                return reminder.model_copy(update={"notification_note": LINKED_DISCORD_NOTE})
            item = owned_reminder(storage_db, owner_key, reminder_id)
            return _duplicate_standalone(storage_db, item, request_id, now)
