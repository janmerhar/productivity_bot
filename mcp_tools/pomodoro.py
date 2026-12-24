from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime, timedelta
from math import ceil
from typing import Annotated, Literal
from uuid import uuid4

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field
from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError, PyMongoError

from mcp_tools.auth import Identity
from mcp_tools.events import _now, active_subscription
from mcp_tools.reminders import stored_time
from mcp_tools.todo import CREATE, MODIFY, READ
from services.todo_service import TodoValidationError, resolve_todo_account


Mode = Literal["focus", "break"]
Minutes = Annotated[int, Field(strict=True, gt=0)]
RequestId = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^\S+$")]
MAX_PENDING = 32
RETAIN_TERMINAL = 20


def public_timer(item: dict | None, now: datetime) -> dict:
    if item is None:
        return {"state": "empty"}
    end = stored_time(item.get("end_at"))
    remaining = max(0, (end - now).total_seconds()) if end else item.get("remaining_seconds", 0)
    return {
        "session_id": item["session_id"], "mode": item["mode"], "state": item["state"],
        "duration_minutes": item["duration_minutes"], "end_at": end.isoformat() if end else None,
        "remaining_seconds": ceil(remaining), "streak": item["streak"],
        "best_streak": item["best_streak"],
        "auto_cycle": item["auto_cycle"], "focus_minutes": item["focus_minutes"],
        "break_minutes": item["break_minutes"],
        "notifications": [
            {"event_id": event["event_id"], "session_id": event["session_id"], "mode": event["mode"],
             "completed_at": stored_time(event["completed_at"]).isoformat(),
             "state": event["state"], "attempts": event["attempts"]}
            for event in item.get("notifications", [])
        ],
        "notification_failure": item.get("notification_failure"),
        "notification_failure_count": item.get("notification_failure_count", 0),
    }


def phase(mode: str, duration: int | None, now: datetime) -> dict:
    minutes = duration if duration is not None else (30 if mode == "focus" else 5)
    try:
        end = now + timedelta(minutes=minutes)
    except OverflowError:
        raise ToolError("Duration is too large.") from None
    return {
        "phase_id": uuid4().hex, "mode": mode, "state": "running",
        "duration_minutes": minutes, "end_at": end, "remaining_seconds": 0,
    }


def phase_query(item: dict) -> dict:
    return {key: item[key] for key in ("_id", "session_id", "phase_id", "revision")}


def change_timer(db: Database, item: dict, changes: dict) -> dict:
    result = db.mcp_pomodoros.find_one_and_update(
        phase_query(item), {"$set": changes, "$inc": {"revision": 1}},
        return_document=ReturnDocument.AFTER,
    )
    if result is None:
        raise ToolError("Timer changed. Refresh and retry.")
    return result


def bind_subscription(db: Database, owner, now: datetime) -> dict:
    try:
        subscription = active_subscription(db, owner, now, name="pomodoro.completed")
    except (RuntimeError, ValueError):
        raise ToolError("Pomodoro monitoring unavailable. Ask ChatGPT to monitor pomodoro.completed first.") from None
    if subscription:
        return {"subscription_id": subscription["_id"], "generation": subscription["generation"]}
    raise ToolError("Ask ChatGPT to monitor pomodoro.completed in this chat first.")


def reconcile(db: Database, item: dict | None, now: datetime, *, fail_on_conflict: bool = False) -> dict | None:
    if not item or item["state"] != "running" or stored_time(item["end_at"]) > now:
        return item
    streak = item["streak"] + (item["mode"] == "focus")
    changes = {"state": "completed", "remaining_seconds": 0, "streak": streak,
               "best_streak": max(item["best_streak"], streak), "auto_cycle": False}
    if item["auto_cycle"]:
        mode = "break" if item["mode"] == "focus" else "focus"
        try:
            upcoming = phase(mode, item[f"{mode}_minutes"], stored_time(item["end_at"]))
        except ToolError:
            upcoming = None
        if upcoming and upcoming["end_at"] > now:
            changes.update(upcoming, auto_cycle=True)
    update = {"$set": changes, "$inc": {"revision": 1}}
    if item.get("binding"):
        pending = [event for event in item.get("notifications", []) if event["state"] == "pending"]
        if len(pending) >= MAX_PENDING:
            changes.update(state="completed", auto_cycle=False, phase_id=item["phase_id"],
                           mode=item["mode"], end_at=item["end_at"], duration_minutes=item["duration_minutes"],
                           notification_failure={"reason": "queue_full", "session_id": item["session_id"],
                                                 "completed_at": stored_time(item["end_at"]).isoformat()})
            update["$inc"]["notification_failure_count"] = 1
        else:
            terminal = [event["event_id"] for event in item.get("notifications", []) if event["state"] != "pending"]
            if len(terminal) > RETAIN_TERMINAL:
                # Only terminal records are pruned; pending occurrences survive every phase/session change.
                db.mcp_pomodoros.update_one({"_id": item["_id"]}, {"$pull": {
                    "notifications": {"event_id": {"$in": terminal[:-RETAIN_TERMINAL]}, "state": {"$ne": "pending"}},
                }})
            update["$push"] = {"notifications": {
                "event_id": uuid4().hex, "session_id": item["session_id"], "mode": item["mode"],
                "completed_at": item["end_at"], **item["binding"],
                "state": "pending", "attempts": 0, "next_attempt_at": now,
            }}
    result = db.mcp_pomodoros.find_one_and_update(
        phase_query(item), update,
        return_document=ReturnDocument.AFTER,
    )
    # A competing completion or control wins; never apply the obsolete phase again.
    if result is None and fail_on_conflict:
        raise ToolError("Timer changed. Refresh and retry.")
    return result if result else db.mcp_pomodoros.find_one({"_id": item["_id"]})


def replay_start(db: Database, owner, request_id: str, arguments: dict, item: dict | None) -> dict | None:
    if item and item["request"]["request_id"] == request_id:
        request = item["request"]
    else:
        request = db.mcp_pomodoro_requests.find_one({"_id": {"owner": owner, "request_id": request_id}})
    if request:
        if request["arguments"] != arguments:
            raise ToolError("This request_id is already used for a different start.")
        return request["result"]
    return None


def register_pomodoro_tools(
    mcp: FastMCP, db: Database, current_identity: Callable[[], Identity],
    *, discord_db: Database | None = None,
) -> None:
    @contextmanager
    def account(*, write=False, create=False):
        identity = current_identity()
        if write and not identity.can_write:
            raise ToolError("Task write access required.")
        try:
            with resolve_todo_account(db, identity, discord_db, create=create) as (_, _, owner):
                now = _now()
                now = now.replace(microsecond=now.microsecond // 1000 * 1000)
                yield owner, now
        except PyMongoError:
            raise ToolError("Pomodoro database unavailable.") from None
        except TodoValidationError as exc:
            raise ToolError(str(exc)) from None

    @mcp.tool(annotations=CREATE)
    def start_pomodoro(request_id: RequestId, mode: Mode = "focus", duration_minutes: Minutes | None = None) -> dict:
        """Start a personal timer (focus 30 minutes, break 5). One running or paused session
        per account. Generate a fresh UUID request_id; reuse it only to retry the same start.
        Monitor pomodoro.completed first. Timers and streaks are independent of Discord.
        """
        with account(write=True, create=True) as (owner, now):
            args = {"mode": mode, "duration_minutes": duration_minutes}
            old = db.mcp_pomodoros.find_one({"_id": owner})
            replay = replay_start(db, owner, request_id, args, old)
            if replay is not None:
                return replay
            try:
                old = reconcile(db, old, now, fail_on_conflict=True)
            except ToolError:
                current = db.mcp_pomodoros.find_one({"_id": owner})
                replay = replay_start(db, owner, request_id, args, current)
                if replay is not None:
                    return replay
                raise
            if old and old["state"] in ("running", "paused"):
                raise ToolError("A timer is already running or paused. Stop it first.")
            item = {
                "_id": owner, "session_id": uuid4().hex, "revision": 0,
                "streak": old["streak"] if old else 0,
                "best_streak": old["best_streak"] if old else 0,
                "auto_cycle": False, "focus_minutes": 30, "break_minutes": 5,
                **phase(mode, duration_minutes, now),
                "binding": bind_subscription(db, owner, now),
            }
            result = public_timer(item, now)
            item["request"] = {"request_id": request_id, "arguments": args, "result": result}
            if old:
                previous = {"owner": owner, "request_id": old["request"]["request_id"]}
                db.mcp_pomodoro_requests.update_one(
                    {"_id": previous}, {"$setOnInsert": old["request"]}, upsert=True,
                )
                item["revision"] = old["revision"] + 1
                if db.mcp_pomodoros.update_one(phase_query(old), {"$set": {
                    key: value for key, value in item.items() if key != "_id"
                }}).matched_count:
                    return result
            else:
                try:
                    db.mcp_pomodoros.insert_one(item)
                    return result
                except DuplicateKeyError:
                    pass
            current = db.mcp_pomodoros.find_one({"_id": owner})
            replay = replay_start(db, owner, request_id, args, current)
            if replay is not None:
                return replay
            raise ToolError("Timer changed. Refresh and retry.")

    @mcp.tool(annotations=READ)
    def get_pomodoro() -> dict:
        """Inspect your personal timer, reconciling an elapsed phase. Paused time does not elapse."""
        with account() as (owner, now):
            item = db.mcp_pomodoros.find_one({"_id": owner}) if owner else None
            return public_timer(reconcile(db, item, now), now)

    def controlled(owner, now, states):
        original = db.mcp_pomodoros.find_one({"_id": owner}) if owner else None
        item = reconcile(db, original, now, fail_on_conflict=True)
        if not item or item["state"] not in states:
            raise ToolError("No timer in the required state. Refresh your timer status.")
        if item["session_id"] != original["session_id"] or item["phase_id"] != original["phase_id"]:
            raise ToolError("Timer changed. Refresh and retry.")
        return item

    @mcp.tool(annotations=MODIFY)
    def pause_pomodoro() -> dict:
        """Pause your running timer. Its remaining time stays fixed until resumed."""
        with account(write=True) as (owner, now):
            item = controlled(owner, now, ("running",))
            remaining = (stored_time(item["end_at"]) - now).total_seconds()
            return public_timer(change_timer(db, item, {
                "state": "paused", "remaining_seconds": remaining, "end_at": None,
            }), now)

    @mcp.tool(annotations=MODIFY)
    def resume_pomodoro() -> dict:
        """Resume your paused timer from its saved remaining time."""
        with account(write=True) as (owner, now):
            item = controlled(owner, now, ("paused",))
            return public_timer(change_timer(db, item, {
                "state": "running", "end_at": now + timedelta(seconds=item["remaining_seconds"]),
                "remaining_seconds": 0,
                "binding": bind_subscription(db, owner, now),
            }), now)

    @mcp.tool(annotations=MODIFY)
    def extend_pomodoro(minutes: Annotated[int, Field(strict=True, ge=1, le=240)] = 5) -> dict:
        """Add 1–240 whole minutes to your running timer; default five minutes."""
        with account(write=True) as (owner, now):
            item = controlled(owner, now, ("running",))
            try:
                end = stored_time(item["end_at"]) + timedelta(minutes=minutes)
            except OverflowError:
                raise ToolError("Duration is too large.") from None
            return public_timer(change_timer(db, item, {
                "end_at": end, "duration_minutes": item["duration_minutes"] + minutes,
            }), now)

    @mcp.tool(annotations=MODIFY)
    def stop_pomodoro() -> dict:
        """Stop a running or paused timer, resetting the current streak and retaining your best."""
        with account(write=True) as (owner, now):
            item = controlled(owner, now, ("running", "paused"))
            return public_timer(change_timer(db, item, {
                "state": "stopped", "end_at": None, "remaining_seconds": 0, "streak": 0,
                "auto_cycle": False,
            }), now)

    @mcp.tool(annotations=MODIFY)
    def restart_pomodoro(mode: Mode, duration_minutes: Minutes | None = None) -> dict:
        """Restart a completed personal phase as focus or break, retaining your current streak."""
        with account(write=True) as (owner, now):
            item = controlled(owner, now, ("completed",))
            return public_timer(change_timer(db, item, {
                **phase(mode, duration_minutes, now), "binding": bind_subscription(db, owner, now),
            }), now)

    @mcp.tool(annotations=MODIFY)
    def set_pomodoro_auto_cycle(
        enabled: Annotated[bool, Field(strict=True)], focus_minutes: Minutes = 30, break_minutes: Minutes = 5,
    ) -> dict:
        """Configure automatic focus/break cycles without changing the current phase end.
        A long offline interval completes only the recorded phase and disables auto-cycle.
        """
        with account(write=True) as (owner, now):
            item = controlled(owner, now, ("running", "paused"))
            boundary = stored_time(item["end_at"]) if item["state"] == "running" else now + timedelta(seconds=item["remaining_seconds"])
            phase("focus", focus_minutes, boundary)
            phase("break", break_minutes, boundary)
            return public_timer(change_timer(db, item, {
                "auto_cycle": enabled, "focus_minutes": focus_minutes, "break_minutes": break_minutes,
            }), now)
