from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from math import ceil
from threading import Lock
from typing import Any
from uuid import uuid4

from fastmcp.exceptions import ToolError
from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from mcp_tools.pomodoro_state import replay_start
from schemas.pomodoro import Pomodoro, PomodoroJobData
from schemas.schedules import OneTimeSchedule2


_locks: dict[tuple[int, str, int], Lock] = {}
_locks_guard = Lock()


def _user_lock(db: Database, user_id: int) -> Lock:
    key = (id(db.client), db.name, user_id)
    with _locks_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = Lock()
            _locks[key] = lock
        return lock


def _is_truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return False


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _positive_int(value: Any, default: int) -> int:
    parsed = _safe_int(value, default=0)
    return parsed if parsed > 0 else default


def _optional_positive_int(value: Any) -> int | None:
    parsed = _safe_int(value, default=0)
    return parsed if parsed > 0 else None


def _mode(value: Any) -> str:
    normalized = str(value or "").strip().lower()
    return normalized if normalized in ("focus", "break") else "focus"


def _local_naive(value: datetime) -> datetime:
    return value.astimezone().replace(tzinfo=None)


def _stored_local_utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.astimezone()
    return parsed.astimezone(UTC)


def _stored_utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _task_end(task: dict) -> datetime | None:
    schedule = task.get("schedule")
    if not isinstance(schedule, Mapping):
        return None
    return _stored_local_utc(schedule.get("datetime"))


def _task_revision(task: dict) -> int:
    value = task.get("revision")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _revision_match(revision: int) -> dict:
    if revision == 0:
        return {"revision": {"$in": [0, None]}}
    return {"revision": revision}


def _personal_query(user_id: int) -> dict:
    return {
        "type": "pomodoro",
        "guild_id": None,
        "data.user": str(user_id),
    }


def _update_task(db: Database, task: dict, update: dict) -> dict:
    update = {**update, "$inc": {"revision": 1}}
    updated = db.tasks.find_one_and_update(
        {
            "_id": task["_id"],
            "last_run": None,
            **_revision_match(_task_revision(task)),
        },
        update,
        return_document=ReturnDocument.AFTER,
    )
    if updated is None:
        raise ToolError("Timer changed. Refresh and retry.")
    return updated


def _mark_run(db: Database, task: dict, now: datetime) -> dict:
    last_run = now.astimezone(UTC).replace(tzinfo=None)
    last_run = last_run.replace(
        microsecond=(last_run.microsecond // 1000) * 1000,
    )
    updated = db.tasks.find_one_and_update(
        {
            "_id": task["_id"],
            "last_run": None,
            **_revision_match(_task_revision(task)),
        },
        {"$set": {"last_run": last_run}, "$inc": {"revision": 1}},
        return_document=ReturnDocument.AFTER,
    )
    if updated is None:
        raise ToolError("Timer changed. Refresh and retry.")
    return updated


def _retire_pending_task(db: Database, task: dict | None, now: datetime) -> None:
    if task is None or task.get("last_run") is not None:
        return
    _mark_run(db, task, now)


def _data_values(task: dict) -> dict:
    data = task.get("data") or {}
    mode = _mode(data.get("mode"))
    duration = _safe_int(data.get("total_duration_minutes"), 0)
    if duration <= 0:
        duration = _safe_int(data.get("duration"), 0)
    if duration <= 0:
        duration = 30 if mode == "focus" else 5
    return {
        "mode": mode,
        "duration": duration,
        "streak": _safe_int(data.get("streak"), 0),
        "focus_minutes": _positive_int(data.get("focus_duration"), 30),
        "break_minutes": _positive_int(data.get("break_duration"), 5),
        "raw_focus": _optional_positive_int(data.get("focus_duration")),
        "raw_break": _optional_positive_int(data.get("break_duration")),
        "auto_cycle": _is_truthy(data.get("auto_cycle")),
    }


def _session_id(task: dict) -> str:
    return str(task.get("mcp_session_id") or task.get("_id"))


def _build_public(
    *,
    session_id: str,
    state: str,
    mode: str,
    duration_minutes: int,
    end_at: datetime | None = None,
    remaining_seconds: int = 0,
    streak: int = 0,
    best_streak: int = 0,
    auto_cycle: bool = False,
    focus_minutes: int = 30,
    break_minutes: int = 5,
) -> Pomodoro:
    return Pomodoro(
        session_id=session_id,
        mode=mode,
        state=state,
        duration_minutes=duration_minutes,
        end_at=end_at.isoformat() if end_at is not None else None,
        remaining_seconds=remaining_seconds,
        streak=streak,
        best_streak=best_streak,
        auto_cycle=auto_cycle,
        focus_minutes=focus_minutes,
        break_minutes=break_minutes,
        notifications=[],
        notification_failure=None,
        notification_failure_count=0,
    )


def _read_best(db: Database, user_id: int) -> int:
    doc = db.user_stats.find_one(
        {"user_id": str(user_id)},
        {"pomodoro": 1},
    )
    if not doc:
        return 0
    return max(0, _safe_int((doc.get("pomodoro") or {}).get("best_streak"), 0))


def _record_best(db: Database, user_id: int, streak: int, account_id) -> None:
    if streak <= 0:
        return
    update = {"$max": {"pomodoro.best_streak": streak}}
    if account_id is not None:
        update["$setOnInsert"] = {"account_id": account_id}
    db.user_stats.update_one(
        {"user_id": str(user_id)},
        update,
        upsert=True,
    )


def _read_stopped_marker(db: Database, user_id: int) -> dict | None:
    doc = db.user_stats.find_one(
        {"user_id": str(user_id)},
        {"pomodoro.mcp_stopped": 1},
    )
    if not doc:
        return None
    marker = (doc.get("pomodoro") or {}).get("mcp_stopped")
    return marker if isinstance(marker, Mapping) else None


def _write_stopped_marker(
    db: Database,
    user_id: int,
    account_id,
    marker: dict,
) -> None:
    update = {"$set": {"pomodoro.mcp_stopped": marker}}
    if account_id is not None:
        update["$setOnInsert"] = {"account_id": account_id}
    db.user_stats.update_one(
        {"user_id": str(user_id)},
        update,
        upsert=True,
    )


def _clear_stopped_marker(db: Database, user_id: int) -> None:
    db.user_stats.update_one(
        {"user_id": str(user_id)},
        {"$unset": {"pomodoro.mcp_stopped": ""}},
    )


def _running_public(task: dict, now: datetime, best_streak: int) -> Pomodoro:
    values = _data_values(task)
    end = _task_end(task)
    remaining = max(0, ceil((end - now).total_seconds())) if end else 0
    return _build_public(
        session_id=_session_id(task),
        state="running",
        mode=values["mode"],
        duration_minutes=values["duration"],
        end_at=end,
        remaining_seconds=remaining,
        streak=values["streak"],
        best_streak=best_streak,
        auto_cycle=values["auto_cycle"],
        focus_minutes=values["focus_minutes"],
        break_minutes=values["break_minutes"],
    )


def _paused_public(task: dict, best_streak: int) -> Pomodoro:
    values = _data_values(task)
    data = task.get("data") or {}
    remaining = _safe_int(data.get("paused_remaining_seconds"), 0)
    if remaining <= 0:
        remaining = values["duration"] * 60
    return _build_public(
        session_id=_session_id(task),
        state="paused",
        mode=values["mode"],
        duration_minutes=values["duration"],
        remaining_seconds=max(0, remaining),
        streak=values["streak"],
        best_streak=best_streak,
        auto_cycle=values["auto_cycle"],
        focus_minutes=values["focus_minutes"],
        break_minutes=values["break_minutes"],
    )


def _completed_public(
    task: dict,
    *,
    streak: int,
    auto_cycle: bool,
    best_streak: int,
) -> Pomodoro:
    values = _data_values(task)
    return _build_public(
        session_id=_session_id(task),
        state="completed",
        mode=values["mode"],
        duration_minutes=values["duration"],
        streak=streak,
        best_streak=best_streak,
        auto_cycle=auto_cycle,
        focus_minutes=values["focus_minutes"],
        break_minutes=values["break_minutes"],
    )


def _stopped_public(marker: Mapping[str, Any], best_streak: int) -> Pomodoro:
    return _build_public(
        session_id=str(marker.get("session_id") or ""),
        state="stopped",
        mode=_mode(marker.get("mode")),
        duration_minutes=_positive_int(marker.get("duration_minutes"), 30),
        best_streak=best_streak,
        focus_minutes=_positive_int(marker.get("focus_minutes"), 30),
        break_minutes=_positive_int(marker.get("break_minutes"), 5),
    )


def _phase_data(
    *,
    user_id: int,
    mode: str,
    duration_minutes: int,
    streak: int,
    focus_duration: int | None,
    break_duration: int | None,
    auto_cycle: bool,
) -> dict:
    data = PomodoroJobData(
        mode=mode,
        duration=str(duration_minutes),
        total_duration_minutes=str(duration_minutes),
        user=str(user_id),
        auto_cycle=auto_cycle,
        streak=streak,
        focus_duration=(
            str(focus_duration) if focus_duration is not None else None
        ),
        break_duration=(
            str(break_duration) if break_duration is not None else None
        ),
    ).model_dump(exclude_none=True)
    return data


def _insert_task(
    db: Database,
    *,
    user_id: int,
    account_id,
    mode: str,
    duration_minutes: int,
    streak: int,
    focus_duration: int | None,
    break_duration: int | None,
    now: datetime,
    request_id: str | None = None,
) -> dict:
    try:
        end_local = (
            _local_naive(now).replace(microsecond=0)
            + timedelta(minutes=duration_minutes)
        )
    except OverflowError:
        raise ToolError("Duration is too large.") from None
    document = {
        "guild_id": None,
        "channel_id": None,
        "type": "pomodoro",
        "data": _phase_data(
            user_id=user_id,
            mode=mode,
            duration_minutes=duration_minutes,
            streak=streak,
            focus_duration=focus_duration,
            break_duration=break_duration,
            auto_cycle=False,
        ),
        "schedule": OneTimeSchedule2(datetime=end_local.isoformat()).model_dump(),
        "last_run": None,
        "account_id": account_id,
        "revision": 0,
        "mcp_session_id": uuid4().hex,
    }
    if request_id is not None:
        document["mcp_request_id"] = request_id
    document["_id"] = db.tasks.insert_one(document).inserted_id
    return document


def _inspect(
    db: Database,
    user_id: int,
    account_id,
    now: datetime,
) -> tuple[str, Pomodoro, dict | None]:
    tasks = list(
        db.tasks.find(_personal_query(user_id)).sort("_id", -1)
    )
    running: list[tuple[datetime, dict]] = []
    paused: list[tuple[datetime, dict]] = []
    due: list[tuple[datetime, dict]] = []
    minimum = datetime.min.replace(tzinfo=UTC)
    marker = _read_stopped_marker(db, user_id)
    for task in tasks:
        if task.get("last_run") is not None:
            continue
        data = task.get("data") or {}
        end = _task_end(task)
        if _is_truthy(data.get("paused")):
            paused.append((end or minimum, task))
        elif end is not None and end > now:
            running.append((end, task))
        else:
            due.append((end or minimum, task))

    best = _read_best(db, user_id)
    if running:
        _, task = max(running, key=lambda item: (item[0], str(item[1]["_id"])))
        values = _data_values(task)
        if values["streak"] > best:
            best = values["streak"]
            _record_best(db, user_id, best, account_id)
        return "running", _running_public(task, now, best), task

    if paused:
        _, task = max(paused, key=lambda item: (item[0], str(item[1]["_id"])))
        values = _data_values(task)
        if values["streak"] > best:
            best = values["streak"]
            _record_best(db, user_id, best, account_id)
        return "paused", _paused_public(task, best), task

    if due:
        _, task = max(due, key=lambda item: (item[0], str(item[1]["_id"])))
        values = _data_values(task)
        next_streak = values["streak"] + (1 if values["mode"] == "focus" else 0)
        if next_streak > best:
            best = next_streak
            _record_best(db, user_id, best, account_id)
        # Linked Discord tasks are transitioned and delivered by the bot runner.
        return (
            "completed",
            _completed_public(
                task,
                streak=next_streak,
                auto_cycle=False,
                best_streak=best,
            ),
            task,
        )

    marker_time = (
        _stored_utc(marker.get("stopped_at"))
        if marker is not None
        else None
    )
    history = [task for task in tasks if task.get("last_run") is not None]
    if history:
        completed_task = max(
            history,
            key=lambda task: (
                _stored_utc(task.get("last_run")) or minimum,
                str(task["_id"]),
            ),
        )
        completed_at = _stored_utc(completed_task.get("last_run"))
        if marker is not None and marker_time is not None and (
            completed_at is None or completed_at <= marker_time
        ):
            return "stopped", _stopped_public(marker, best), None
        values = _data_values(completed_task)
        next_streak = values["streak"] + (
            1 if values["mode"] == "focus" else 0
        )
        if next_streak > best:
            best = next_streak
            _record_best(db, user_id, best, account_id)
        return (
            "completed",
            _completed_public(
                completed_task,
                streak=next_streak,
                auto_cycle=False,
                best_streak=best,
            ),
            completed_task,
        )
    if marker is not None:
        return "stopped", _stopped_public(marker, best), None
    return "empty", Pomodoro(state="empty"), None


def get_linked(
    db: Database,
    user_id: int,
    account_id,
    now: datetime,
) -> Pomodoro:
    with _user_lock(db, user_id):
        return _inspect(db, user_id, account_id, now)[1]


def start_linked(
    db: Database,
    mcp_db: Database,
    user_id: int,
    account_id,
    *,
    request_id: str,
    mode: str,
    duration_minutes: int | None,
    now: datetime,
) -> Pomodoro:
    args = {"mode": mode, "duration_minutes": duration_minutes}
    with _user_lock(db, user_id):
        replay = replay_start(mcp_db, account_id, request_id, args, None)
        if replay is not None:
            return replay
        state, _, previous_task = _inspect(db, user_id, account_id, now)
        if state in ("running", "paused"):
            raise ToolError("A timer is already running or paused. Stop it first.")
        resolved_duration = duration_minutes
        if resolved_duration is None:
            resolved_duration = 30 if mode == "focus" else 5
        task = _insert_task(
            db,
            user_id=user_id,
            account_id=account_id,
            mode=mode,
            duration_minutes=resolved_duration,
            streak=0,
            focus_duration=None,
            break_duration=None,
            now=now,
            request_id=request_id,
        )
        best = _read_best(db, user_id)
        result = _running_public(task, now, best)
        request_doc = {
            "_id": {"owner": account_id, "request_id": request_id},
            "request_id": request_id,
            "arguments": args,
            "result": result.model_dump(),
        }
        try:
            mcp_db.mcp_pomodoro_requests.insert_one(request_doc)
        except DuplicateKeyError:
            db.tasks.delete_one({"_id": task["_id"]})
            existing = replay_start(mcp_db, account_id, request_id, args, None)
            if existing is not None:
                return existing
            raise ToolError("This request_id is already used for a different start.") from None
        except Exception:
            db.tasks.delete_one({"_id": task["_id"]})
            raise
        try:
            _retire_pending_task(db, previous_task, now)
        except Exception:
            db.tasks.delete_one({"_id": task["_id"]})
            mcp_db.mcp_pomodoro_requests.delete_one({"_id": request_doc["_id"]})
            raise
        _clear_stopped_marker(db, user_id)
        return result


def pause_linked(
    db: Database,
    user_id: int,
    account_id,
    now: datetime,
) -> Pomodoro:
    with _user_lock(db, user_id):
        state, _, task = _inspect(db, user_id, account_id, now)
        if state != "running" or task is None:
            raise ToolError("No timer in the required state. Refresh your timer status.")
        end = _task_end(task)
        if end is None:
            raise ToolError("Timer changed. Refresh and retry.")
        remaining = max(0, ceil((end - now).total_seconds()))
        if remaining <= 0:
            raise ToolError("That pomodoro already finished or is about to finish.")
        values = _data_values(task)
        updated = _update_task(db, task, {
            "$set": {
                "data.paused": True,
                "data.paused_remaining_seconds": remaining,
                "data.paused_at": _local_naive(now).isoformat(),
                "data.total_duration_minutes": str(values["duration"]),
            },
        })
        best = max(_read_best(db, user_id), values["streak"])
        return _paused_public(updated, best)


def resume_linked(
    db: Database,
    user_id: int,
    account_id,
    now: datetime,
) -> Pomodoro:
    with _user_lock(db, user_id):
        state, _, task = _inspect(db, user_id, account_id, now)
        if state != "paused" or task is None:
            raise ToolError("No timer in the required state. Refresh your timer status.")
        values = _data_values(task)
        remaining = _safe_int(
            (task.get("data") or {}).get("paused_remaining_seconds"),
            0,
        )
        if remaining <= 0:
            remaining = values["duration"] * 60
        if remaining <= 0:
            raise ToolError(
                "I couldn't resume that pomodoro because remaining time is missing."
            )
        try:
            new_end_local = (
                _local_naive(now).replace(microsecond=0)
                + timedelta(seconds=remaining)
            )
        except OverflowError:
            raise ToolError("Duration is too large.") from None
        updated = _update_task(db, task, {
            "$set": {
                "schedule.datetime": new_end_local.isoformat(),
                "data.paused": False,
                "data.duration": str(values["duration"]),
                "data.total_duration_minutes": str(values["duration"]),
            },
            "$unset": {
                "data.paused_remaining_seconds": "",
                "data.paused_at": "",
            },
        })
        best = max(_read_best(db, user_id), values["streak"])
        return _running_public(updated, now, best)


def extend_linked(
    db: Database,
    user_id: int,
    account_id,
    now: datetime,
    *,
    minutes: int,
) -> Pomodoro:
    with _user_lock(db, user_id):
        state, _, task = _inspect(db, user_id, account_id, now)
        if state != "running" or task is None:
            raise ToolError("No timer in the required state. Refresh your timer status.")
        end = _task_end(task)
        if end is None:
            raise ToolError("Timer changed. Refresh and retry.")
        values = _data_values(task)
        new_duration = values["duration"] + minutes
        try:
            new_end = end + timedelta(minutes=minutes)
        except OverflowError:
            raise ToolError("Duration is too large.") from None
        updated = _update_task(db, task, {
            "$set": {
                "schedule.datetime": _local_naive(new_end).isoformat(),
                "data.duration": str(new_duration),
                "data.total_duration_minutes": str(new_duration),
            },
        })
        best = max(_read_best(db, user_id), values["streak"])
        return _running_public(updated, now, best)


def stop_linked(
    db: Database,
    user_id: int,
    account_id,
    now: datetime,
) -> Pomodoro:
    with _user_lock(db, user_id):
        state, _, task = _inspect(db, user_id, account_id, now)
        if state not in ("running", "paused") or task is None:
            raise ToolError("No timer in the required state. Refresh your timer status.")
        values = _data_values(task)
        result = db.tasks.delete_one({
            "_id": task["_id"],
            "last_run": None,
            **_revision_match(_task_revision(task)),
        })
        if not result.deleted_count:
            raise ToolError("Timer changed. Refresh and retry.")
        best = max(_read_best(db, user_id), values["streak"])
        if values["streak"] > 0:
            _record_best(db, user_id, best, account_id)
        marker = {
            "session_id": _session_id(task),
            "mode": values["mode"],
            "duration_minutes": values["duration"],
            "focus_minutes": values["focus_minutes"],
            "break_minutes": values["break_minutes"],
            "stopped_at": now.astimezone(UTC).isoformat(),
        }
        _write_stopped_marker(db, user_id, account_id, marker)
        return _stopped_public(marker, best)


def set_auto_cycle_linked(
    db: Database,
    user_id: int,
    account_id,
    now: datetime,
    *,
    enabled: bool,
    focus_minutes: int,
    break_minutes: int,
) -> Pomodoro:
    with _user_lock(db, user_id):
        state, _, task = _inspect(db, user_id, account_id, now)
        if state not in ("running", "paused") or task is None:
            raise ToolError("No timer in the required state. Refresh your timer status.")
        values = _data_values(task)
        if state == "running":
            boundary = _task_end(task)
            if boundary is None:
                raise ToolError("Timer changed. Refresh and retry.")
        else:
            remaining = _safe_int(
                (task.get("data") or {}).get("paused_remaining_seconds"),
                0,
            )
            if remaining <= 0:
                remaining = values["duration"] * 60
            boundary = now + timedelta(seconds=remaining)
        try:
            boundary + timedelta(minutes=focus_minutes)
            boundary + timedelta(minutes=break_minutes)
        except OverflowError:
            raise ToolError("Duration is too large.") from None
        updated = _update_task(db, task, {
            "$set": {
                "data.auto_cycle": enabled,
                "data.focus_duration": str(focus_minutes),
                "data.break_duration": str(break_minutes),
            },
        })
        best = max(_read_best(db, user_id), values["streak"])
        if state == "running":
            return _running_public(updated, now, best)
        return _paused_public(updated, best)


def restart_linked(
    db: Database,
    user_id: int,
    account_id,
    now: datetime,
    *,
    mode: str,
    duration_minutes: int | None,
) -> Pomodoro:
    with _user_lock(db, user_id):
        state, completed, task = _inspect(db, user_id, account_id, now)
        if state != "completed" or task is None:
            raise ToolError("No timer in the required state. Refresh your timer status.")
        values = _data_values(task)
        resolved_duration = duration_minutes
        if resolved_duration is None:
            resolved_duration = (
                values["focus_minutes"]
                if mode == "focus"
                else values["break_minutes"]
            )
        new_task = _insert_task(
            db,
            user_id=user_id,
            account_id=account_id,
            mode=mode,
            duration_minutes=resolved_duration,
            streak=completed.streak or 0,
            focus_duration=values["raw_focus"],
            break_duration=values["raw_break"],
            now=now,
        )
        try:
            _retire_pending_task(db, task, now)
        except Exception:
            db.tasks.delete_one({"_id": new_task["_id"]})
            raise
        stored_best = _read_best(db, user_id)
        best = max(stored_best, completed.streak or 0)
        if best > stored_best:
            _record_best(db, user_id, best, account_id)
        _clear_stopped_marker(db, user_id)
        return _running_public(new_task, now, best)
