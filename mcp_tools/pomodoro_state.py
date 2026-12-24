from datetime import datetime, timedelta
from math import ceil
from typing import Required, TypedDict
from uuid import uuid4

from fastmcp.exceptions import ToolError
from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from mcp_tools.time_utils import stored_time


MAX_PENDING = 32
RETAIN_TERMINAL = 20


class PomodoroNotification(TypedDict):
    event_id: str
    session_id: str
    mode: str
    completed_at: str
    state: str
    attempts: int


class NotificationFailure(TypedDict):
    reason: str
    session_id: str
    completed_at: str


class Pomodoro(TypedDict, total=False):
    state: Required[str]
    session_id: str
    mode: str
    duration_minutes: int
    end_at: str | None
    remaining_seconds: int
    streak: int
    best_streak: int
    auto_cycle: bool
    focus_minutes: int
    break_minutes: int
    notifications: list[PomodoroNotification]
    notification_failure: NotificationFailure | None
    notification_failure_count: int


def public_timer(item: dict | None, now: datetime) -> Pomodoro:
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


def reconcile(db: Database, item: dict | None, now: datetime, *, fail_on_conflict: bool = False) -> dict | None:
    if not item or item["state"] != "running" or stored_time(item["end_at"]) > now:
        return item
    streak = item["streak"] + (item["mode"] == "focus")
    changes = {
        "state": "completed", "remaining_seconds": 0, "streak": streak,
        "best_streak": max(item["best_streak"], streak), "auto_cycle": False,
    }
    upcoming = _next_phase(item, now)
    if upcoming:
        changes.update(upcoming, auto_cycle=True)
    update = {"$set": changes, "$inc": {"revision": 1}}
    if item.get("binding"):
        pending = [event for event in item.get("notifications", []) if event["state"] == "pending"]
        if len(pending) >= MAX_PENDING:
            changes.update(
                state="completed", auto_cycle=False, phase_id=item["phase_id"],
                mode=item["mode"], end_at=item["end_at"], duration_minutes=item["duration_minutes"],
                notification_failure={
                    "reason": "queue_full", "session_id": item["session_id"],
                    "completed_at": stored_time(item["end_at"]).isoformat(),
                },
            )
            update["$inc"]["notification_failure_count"] = 1
        else:
            _prune_terminal_notifications(db, item)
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


def _next_phase(item: dict, now: datetime) -> dict | None:
    if not item["auto_cycle"]:
        return None
    mode = "break" if item["mode"] == "focus" else "focus"
    try:
        upcoming = phase(mode, item[f"{mode}_minutes"], stored_time(item["end_at"]))
    except ToolError:
        return None
    return upcoming if upcoming["end_at"] > now else None


def _prune_terminal_notifications(db: Database, item: dict) -> None:
    # Only terminal records are pruned; pending occurrences survive every phase/session change.
    terminal = [event["event_id"] for event in item.get("notifications", []) if event["state"] != "pending"]
    if len(terminal) > RETAIN_TERMINAL:
        db.mcp_pomodoros.update_one({"_id": item["_id"]}, {"$pull": {
            "notifications": {"event_id": {"$in": terminal[:-RETAIN_TERMINAL]}, "state": {"$ne": "pending"}},
        }})


def _save_start(db: Database, owner, old: dict | None, item: dict) -> bool:
    if old:
        previous = {"owner": owner, "request_id": old["request"]["request_id"]}
        db.mcp_pomodoro_requests.update_one(
            {"_id": previous}, {"$setOnInsert": old["request"]}, upsert=True,
        )
        item["revision"] = old["revision"] + 1
        return bool(db.mcp_pomodoros.update_one(phase_query(old), {"$set": {
            key: value for key, value in item.items() if key != "_id"
        }}).matched_count)
    try:
        db.mcp_pomodoros.insert_one(item)
        return True
    except DuplicateKeyError:
        return False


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
