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
from mcp_tools.events import _now
from mcp_tools.reminders import stored_time
from mcp_tools.todo import CREATE, MODIFY, READ
from services.todo_service import account_id


Mode = Literal["focus", "break"]
Minutes = Annotated[int, Field(strict=True, gt=0)]
RequestId = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^\S+$")]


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


def reconcile(db: Database, item: dict | None, now: datetime) -> dict | None:
    if not item or item["state"] != "running" or stored_time(item["end_at"]) > now:
        return item
    streak = item["streak"] + (item["mode"] == "focus")
    changes = {"state": "completed", "remaining_seconds": 0, "streak": streak,
               "best_streak": max(item["best_streak"], streak), "auto_cycle": False}
    if item["auto_cycle"]:
        mode = "break" if item["mode"] == "focus" else "focus"
        upcoming = phase(mode, item[f"{mode}_minutes"], stored_time(item["end_at"]))
        if upcoming["end_at"] > now:
            changes.update(upcoming, auto_cycle=True)
    result = db.mcp_pomodoros.find_one_and_update(
        phase_query(item), {"$set": changes, "$inc": {"revision": 1}},
        return_document=ReturnDocument.AFTER,
    )
    # A competing completion or control wins; never apply the obsolete phase again.
    return result if result else db.mcp_pomodoros.find_one({"_id": item["_id"]})


def register_pomodoro_tools(
    mcp: FastMCP, db: Database, current_identity: Callable[[], Identity],
) -> None:
    @contextmanager
    def account(*, write=False, create=False):
        identity = current_identity()
        if write and not identity.can_write:
            raise ToolError("Task write access required.")
        try:
            owner = account_id(db, identity.issuer, identity.subject, create=create)
            now = _now()
            now = now.replace(microsecond=now.microsecond // 1000 * 1000)
            yield owner, now
        except PyMongoError:
            raise ToolError("Pomodoro database unavailable.") from None

    @mcp.tool(annotations=CREATE)
    def start_pomodoro(request_id: RequestId, mode: Mode = "focus", duration_minutes: Minutes | None = None) -> dict:
        """Start a personal timer (focus 30 minutes, break 5). One running or paused session
        per account. Generate a fresh UUID request_id; reuse it only to retry the same start.
        Timers and streaks are independent of Discord. Local mode has no outbound worker.
        """
        with account(write=True, create=True) as (owner, now):
            args = {"mode": mode, "duration_minutes": duration_minutes}
            key = {"owner": owner, "request_id": request_id}
            old = db.mcp_pomodoros.find_one({"_id": owner})
            request = db.mcp_pomodoro_requests.find_one({"_id": key})
            if old and old["request"]["request_id"] == request_id:
                request = old["request"]
            if request:
                if request["arguments"] != args:
                    raise ToolError("This request_id is already used for a different start.")
                return request["result"]
            old = reconcile(db, old, now)
            if old and old["state"] in ("running", "paused"):
                raise ToolError("A timer is already running or paused. Stop it first.")
            item = {
                "_id": owner, "session_id": uuid4().hex, "revision": 0,
                "streak": old["streak"] if old else 0,
                "best_streak": old["best_streak"] if old else 0,
                "auto_cycle": False, "focus_minutes": 30, "break_minutes": 5,
                **phase(mode, duration_minutes, now),
            }
            result = public_timer(item, now)
            item["request"] = {"request_id": request_id, "arguments": args, "result": result}
            if old:
                previous = {"owner": owner, "request_id": old["request"]["request_id"]}
                db.mcp_pomodoro_requests.update_one(
                    {"_id": previous}, {"$setOnInsert": old["request"]}, upsert=True,
                )
                item["revision"] = old["revision"] + 1
                if db.mcp_pomodoros.replace_one(phase_query(old), item).matched_count:
                    return result
            else:
                try:
                    db.mcp_pomodoros.insert_one(item)
                    return result
                except DuplicateKeyError:
                    pass
            current = db.mcp_pomodoros.find_one({"_id": owner})
            if current and current["request"]["request_id"] == request_id and current["request"]["arguments"] == args:
                return current["request"]["result"]
            raise ToolError("Timer changed. Refresh and retry.")

    @mcp.tool(annotations=READ)
    def get_pomodoro() -> dict:
        """Inspect your personal timer, reconciling an elapsed phase. Paused time does not elapse."""
        with account() as (owner, now):
            item = db.mcp_pomodoros.find_one({"_id": owner}) if owner else None
            return public_timer(reconcile(db, item, now), now)

    def controlled(owner, now, states):
        original = db.mcp_pomodoros.find_one({"_id": owner}) if owner else None
        item = reconcile(db, original, now)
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
            return public_timer(change_timer(db, item, phase(mode, duration_minutes, now)), now)

    @mcp.tool(annotations=MODIFY)
    def set_pomodoro_auto_cycle(
        enabled: Annotated[bool, Field(strict=True)], focus_minutes: Minutes = 30, break_minutes: Minutes = 5,
    ) -> dict:
        """Configure automatic focus/break cycles without changing the current phase end.
        A long offline interval completes only the recorded phase and disables auto-cycle.
        """
        with account(write=True) as (owner, now):
            item = controlled(owner, now, ("running", "paused"))
            phase("focus", focus_minutes, now)
            phase("break", break_minutes, now)
            return public_timer(change_timer(db, item, {
                "auto_cycle": enabled, "focus_minutes": focus_minutes, "break_minutes": break_minutes,
            }), now)
