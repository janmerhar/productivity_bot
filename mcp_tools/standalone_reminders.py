from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bson import ObjectId
from croniter import croniter
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field
from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError, PyMongoError

from mcp_tools.auth import Identity
from mcp_tools.events import _now, active_reminder_subscription
from mcp_tools.reminders import parse_time, stored_time
from mcp_tools.todo import CREATE, MODIFY, READ, Description, Limit, Offset, Title
from services.todo_service import _check_text, TodoValidationError, resolve_todo_account


def occurrence(subscription: dict, when: datetime) -> dict:
    return {
        "event_id": uuid4().hex, "subscription_id": subscription["_id"],
        "generation": subscription["generation"], "state": "pending", "attempts": 0,
        "next_attempt_at": when,
    }


def schedule_values(remind_at, cron, timezone, expires_at) -> dict:
    if remind_at is not None:
        if cron is not None or timezone is not None:
            raise ToolError("Choose remind_at or cron with timezone.")
        schedule = {"remind_at": parse_time(remind_at).isoformat()}
    else:
        if not cron or not timezone or len(cron.split()) != 5 or not croniter.is_valid(cron):
            raise ToolError("Provide a five-field cron expression and IANA timezone.")
        try:
            ZoneInfo(timezone)
        except (ValueError, ZoneInfoNotFoundError):
            raise ToolError("Use a valid IANA timezone.") from None
        schedule = {"cron": " ".join(cron.split()), "timezone": timezone}
    schedule["expires_at"] = parse_time(expires_at).isoformat() if expires_at else None
    return schedule


def next_occurrence(schedule: dict, after: datetime) -> datetime | None:
    if schedule.get("remind_at"):
        candidate = parse_time(schedule["remind_at"])
        if candidate <= after:
            return None
    else:
        zone = ZoneInfo(schedule["timezone"])
        # Iterate naive wall times so DST gaps and folds are resolved explicitly.
        iterator = croniter(schedule["cron"], after.astimezone(zone).replace(tzinfo=None),
                            max_years_between_matches=8)
        try:
            while True:
                wall = iterator.get_next(datetime)
                candidate = wall.replace(tzinfo=zone, fold=0).astimezone(UTC)
                if candidate > after and candidate.astimezone(zone).replace(tzinfo=None) == wall:
                    break
        except ValueError:
            raise ToolError("No matching cron occurrence within eight years.") from None
    expiry = schedule.get("expires_at")
    return None if expiry and candidate >= parse_time(expiry) else candidate


def public_reminder(item: dict) -> dict:
    when = stored_time(item.get("next_occurrence"))
    return {
        "id": str(item["_id"]), "revision": item["revision"],
        "title": item["title"], "description": item.get("description"),
        "status": item["status"], "next_occurrence": when.isoformat() if when else None,
        "remind_at": item["schedule"].get("remind_at"),
        "cron": item["schedule"].get("cron"), "timezone": item["schedule"].get("timezone"),
        "expires_at": item["schedule"].get("expires_at"),
        "paused_until": stored_time(item["paused_until"]).isoformat() if item.get("paused_until") else None,
    }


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
        raise ToolError("Ask ChatGPT to monitor standalone reminders in this chat first.")
    return subscription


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


def register_reminder_tools(
    mcp: FastMCP, db: Database, current_identity: Callable[[], Identity],
    *, discord_db: Database | None = None,
) -> None:
    @contextmanager
    def account(*, write=False, create=False):
        identity = current_identity()
        if write and not identity.can_write:
            raise ToolError("Task write access required.")
        try:
            if create:
                db.mcp_reminders.create_index([("owner", 1), ("request_id", 1)], unique=True)
            with resolve_todo_account(db, identity, discord_db, create=create) as (_, _, owner):
                yield owner
        except PyMongoError:
            raise ToolError("Reminder database unavailable.") from None
        except TodoValidationError as exc:
            raise ToolError(str(exc)) from None

    @mcp.tool(annotations=CREATE)
    def create_reminder(
        title: Title,
        request_id: Annotated[str, Field(min_length=1, max_length=64, pattern=r"^\S+$")],
        remind_at: str | None = None,
        description: Description | None = None,
        cron: str | None = None, timezone: str | None = None, expires_at: str | None = None,
    ) -> dict:
        """Create a personal reminder using remind_at (offset-aware ISO) or five-field cron
        with an IANA timezone. Clarify ambiguous times before calling. Return the interpreted
        schedule for the user to check. expires_at excludes occurrences at or after that time.
        Monitor standalone reminders first. Generate a fresh UUID request_id and reuse it
        only for retries. Title and description together allow 800 characters.
        """
        title = title.strip()
        description = (description or "").strip() or None
        schedule = schedule_values(remind_at, cron, timezone, expires_at)
        with account(write=True, create=True) as owner:
            _check_text(title, description)
            request = {
                "owner": owner, "request_id": request_id, "title": title,
                "description": description, "schedule": schedule,
            }
            existing = db.mcp_reminders.find_one({"owner": owner, "request_id": request_id})
            if existing:
                if existing["request"] == request:
                    return public_reminder(existing)
                raise ToolError("This request_id is already used for a different reminder.")
            now = _now()
            when = next_occurrence(schedule, now)
            if when is None:
                raise ToolError("Choose a future reminder time before expiration.")
            subscription = require_subscription(db, owner, now)
            item = {
                **request, "request": request, "revision": 0, "status": "active",
                "next_occurrence": when, "delivery": occurrence(subscription, when),
            }
            try:
                db.mcp_reminders.insert_one(item)
            except DuplicateKeyError:
                existing = db.mcp_reminders.find_one({"owner": owner, "request_id": request_id})
                if existing and existing["request"] == request:
                    return public_reminder(existing)
                raise ToolError("This request_id is already used for a different reminder.") from None
            return public_reminder(item)

    @mcp.tool(annotations=READ)
    def list_reminders(
        status: Literal["all", "active", "paused", "delivered", "expired", "failed", "cancelled"] = "all",
        limit: Limit = 50,
        offset: Offset = 0,
    ) -> dict:
        """List personal standalone reminders, newest first. Increase offset to page."""
        with account() as owner:
            query = {"owner": owner}
            if owner is None:
                return {"items": [], "has_more": False}
            if status != "all":
                query["status"] = status
            items = list(db.mcp_reminders.find(query).sort("_id", -1).skip(offset).limit(limit + 1))
            return {"items": [public_reminder(item) for item in items[:limit]], "has_more": len(items) > limit}

    @mcp.tool(annotations=READ)
    def get_reminder(reminder_id: str) -> dict:
        """Get a personal standalone reminder by ID, including its interpreted schedule."""
        with account() as owner:
            return public_reminder(owned_reminder(db, owner, reminder_id))

    @mcp.tool(annotations=MODIFY)
    def update_reminder(
        reminder_id: str, title: Title | None = None, description: Description | None = None,
        remind_at: str | None = None,
        cron: str | None = None, timezone: str | None = None, expires_at: str | None = None,
    ) -> dict:
        """Edit a personal reminder. Omit unchanged fields. An empty description clears it.
        Set remind_at to a future offset-aware ISO timestamp to replace the schedule.
        """
        with account(write=True) as owner:
            item = owned_reminder(db, owner, reminder_id)
            changes = {}
            if title is not None:
                changes["title"] = title.strip()
            if description is not None:
                changes["description"] = description.strip() or None
            _check_text(changes.get("title", item["title"]), changes.get("description", item["description"]))
            if any(value is not None for value in (remind_at, cron, timezone, expires_at)):
                old = item["schedule"]
                schedule = schedule_values(
                    remind_at if remind_at is not None else (old.get("remind_at") if cron is None and timezone is None else None),
                    cron if cron is not None else (old.get("cron") if remind_at is None else None),
                    timezone if timezone is not None else (old.get("timezone") if remind_at is None else None),
                    expires_at if expires_at is not None else old.get("expires_at"),
                )
                if schedule != item["schedule"]:
                    now = _now()
                    when = next_occurrence(schedule, now)
                    if when is None:
                        raise ToolError("Choose a future reminder time before expiration.")
                    subscription = require_subscription(db, owner, now)
                    if subscription["_id"] != item["delivery"]["subscription_id"] or subscription["generation"] != item["delivery"]["generation"]:
                        raise ToolError("Monitoring changed. Create a new reminder in this chat.")
                    changes.update(schedule=schedule, next_occurrence=when,
                                   delivery=occurrence(subscription, when), status="active")
                    if item["status"] == "paused":
                        changes["status"] = "paused"
                        changes["delivery"]["state"] = "paused"
                        if item.get("paused_until"):
                            changes["delivery"]["next_attempt_at"] = item["paused_until"]
            return public_reminder(conditional_change(db, item, changes))

    @mcp.tool(annotations=MODIFY)
    def delete_reminder(
        reminder_id: str, revision: Annotated[int, Field(ge=0)], confirm: bool = False,
    ) -> dict:
        """Permanently delete a personal reminder. Show it and ask for confirmation first.
        Pass its revision and confirm=true only after explicit user confirmation.
        """
        with account(write=True) as owner:
            item = owned_reminder(db, owner, reminder_id)
            if not confirm:
                raise ToolError("Confirm permanent deletion of this specific reminder first.")
            if revision != item["revision"]:
                raise ToolError("Reminder changed. Refresh and confirm deletion again.")
            result = db.mcp_reminders.delete_one({
                "_id": item["_id"], "owner": owner, "revision": revision,
            })
            if not result.deleted_count:
                raise ToolError("Reminder changed. Refresh and confirm deletion again.")
            return {"deleted_id": reminder_id}

    def pause(item, until):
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

    @mcp.tool(annotations=MODIFY)
    def pause_reminder(reminder_id: str, until: str | None = None) -> dict:
        """Pause one reminder indefinitely or until a future offset-aware ISO timestamp."""
        with account(write=True) as owner:
            return public_reminder(pause(owned_reminder(db, owner, reminder_id), until))

    @mcp.tool(annotations=MODIFY)
    def resume_reminder(reminder_id: str) -> dict:
        """Resume a paused reminder. Skip missed recurring runs. Past one-time reminders expire."""
        with account(write=True) as owner:
            item = owned_reminder(db, owner, reminder_id)
            if item["status"] != "paused":
                return public_reminder(item)
            return public_reminder(conditional_change(db, item, resumed_changes(db, item, _now())))

    @mcp.tool(annotations=MODIFY)
    def pause_all_reminders(until: str | None = None) -> dict:
        """Pause all active personal standalone reminders, optionally until a future ISO time."""
        if until and parse_time(until) <= _now():
            raise ToolError("Choose a future pause end.")
        with account(write=True) as owner:
            count = 0
            if owner is not None:
                for item in db.mcp_reminders.find({"owner": owner, "status": "active"}):
                    pause(item, until)
                    count += 1
            return {"changed_count": count}

    @mcp.tool(annotations=MODIFY)
    def resume_all_reminders() -> dict:
        """Resume all paused personal standalone reminders. Skip missed runs.
        Return skipped_count for reminders needing a monitoring change or a refreshed edit.
        """
        with account(write=True) as owner:
            count = skipped = 0
            if owner is not None:
                for item in db.mcp_reminders.find({"owner": owner, "status": "paused"}):
                    try:
                        conditional_change(db, item, resumed_changes(db, item, _now()))
                        count += 1
                    except ToolError:
                        skipped += 1
            return {"changed_count": count, "skipped_count": skipped}
