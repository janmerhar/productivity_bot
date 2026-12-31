from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from math import ceil
from threading import Lock
from uuid import uuid4
from zoneinfo import ZoneInfo

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from services.reminder_schedule import stored_utc
from services.todo_service import get_personal
from services.timezone_settings import normalize_timezone
from slack_bot.habits import saved_timezone
from slack_bot.todos import escape_slack_text

DEFAULT_MINUTES = {"focus": 30, "break": 5}
MAX_REQUEST_LENGTH = 200
STATES = ("running", "paused", "completed", "stopped")
SHORTCUT_START_POMODORO = "start_slack_pomodoro"
ACTION_START_TIMER = "start_slack_pomodoro_timer"
ACTION_NEXT_PHASE_TIMER = "next_phase_slack_pomodoro"
ACTION_TIMER_REFRESH = "refresh_slack_pomodoro"
ACTION_PAUSE_TIMER = "pause_slack_pomodoro"
ACTION_RESUME_TIMER = "resume_slack_pomodoro"
ACTION_EXTEND_TIMER = "extend_slack_pomodoro"
ACTION_STOP_TIMER = "stop_slack_pomodoro"
ACTION_RESTART_TIMER = "restart_slack_pomodoro"
ACTION_AUTO_CYCLE_TIMER = "auto_cycle_slack_pomodoro"
ACTION_RETURN_TO_TASK_TIMER = "return_to_task_slack_pomodoro"
MODAL_CONFIGURE_CYCLE = "configure_slack_pomodoro_modal"
MODAL_START_LABEL_TIMER = "start_label_pomodoro_modal"

PAUSE_BLOCK_ID = "pomodoro_pause_block"
RESUME_BLOCK_ID = "pomodoro_resume_block"
EXTEND_BLOCK_ID = "pomodoro_extend_block"
STOP_BLOCK_ID = "pomodoro_stop_block"
RESTART_BLOCK_ID = "pomodoro_restart_block"
CYCLE_BLOCK_ID = "pomodoro_cycle_block"
CYCLE_ENABLED_ACTION_ID = "pomodoro_cycle_enabled"
FOCUS_MINUTES_ACTION_ID = "pomodoro_focus_minutes"
BREAK_MINUTES_ACTION_ID = "pomodoro_break_minutes"
LABEL_BLOCK_ID = "pomodoro_label_block"
LABEL_ACTION_ID = "pomodoro_label"

MAX_LABEL_LENGTH = 100
MAX_PRIVATE_METADATA = 3000
LABEL_ERROR = "Use a single-line label of 1 to 100 characters."
TASK_CONTEXT_UNAVAILABLE = "Linked task is unavailable"

TIMER_ERROR = "Use a positive whole number of minutes."
STALE_TIMER_ERROR = "This timer changed. Refresh and try again."
NO_TIMER_ERROR = "No timer in the required state. Refresh and try again."
ALREADY_ACTIVE_ERROR = "A timer is already running or paused. Stop it first."
TIMEZONE_REQUIRED_MESSAGE = (
    "Set your timezone with `/pbot settings` before using local timer times."
)

_indexed_databases: set[tuple[int, str]] = set()
_index_lock = Lock()


class SlackPomodoroError(ValueError):
    """A timer operation failed validation or its record changed."""


def current_utc() -> datetime:
    return datetime.now(UTC)


def _stamp(value: datetime | None) -> datetime:
    stamp = stored_utc(value) if value is not None else current_utc()
    if stamp is None:
        raise SlackPomodoroError("Use a valid UTC timer time.")
    return stamp


def ensure_pomodoro_indexes(db: Database) -> None:
    key = (id(db.client), db.name)
    if key in _indexed_databases:
        return
    with _index_lock:
        if key in _indexed_databases:
            return
        db.slack_pomodoros.create_index(
            [("team", 1), ("account_id", 1)],
            unique=True,
            name="slack_pomodoros_owner_unique",
        )
        _indexed_databases.add(key)


def normalize_mode(mode: object) -> str:
    if mode not in ("focus", "break"):
        raise SlackPomodoroError("Choose focus or break.")
    return str(mode)


def normalize_minutes(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise SlackPomodoroError(TIMER_ERROR)
    try:
        timedelta(minutes=value)
    except OverflowError:
        raise SlackPomodoroError(TIMER_ERROR) from None
    return value


def _timer_id(team: str, owner: ObjectId) -> str:
    return f"{team}:{owner}"


def _request_id(team: str, owner: ObjectId, request_id: str) -> str:
    return f"{team}:{owner}:{request_id}"


def _doc_end(doc: dict) -> datetime | None:
    return stored_utc(doc.get("end_at"))


def public_timer(
    doc: dict | None,
    now: datetime | None = None,
    *,
    timezone: str | None = None,
) -> dict:
    if doc is None:
        return {"state": "empty"}
    stamp = _stamp(now)
    end = _doc_end(doc)
    state = str(doc.get("state") or "empty")
    if state == "running" and end is not None:
        remaining = ceil(max(0.0, (end - stamp).total_seconds()))
    elif state == "paused":
        remaining = max(0, int(doc.get("remaining_seconds") or 0))
    else:
        remaining = 0
    zone_name = normalize_timezone(timezone) if isinstance(timezone, str) else None
    local_end = None
    if state == "running" and end is not None and zone_name is not None:
        local_end = end.astimezone(ZoneInfo(zone_name)).isoformat()
    return {
        "state": state,
        "session_id": doc.get("session_id"),
        "phase_id": doc.get("phase_id"),
        "revision": int(doc.get("revision") or 0),
        "mode": doc.get("mode"),
        "duration_minutes": doc.get("duration_minutes"),
        "remaining_seconds": remaining,
        "end_at": end.isoformat() if state == "running" and end else None,
        "local_end_at": local_end,
        "timezone": zone_name,
        "streak": int(doc.get("streak") or 0),
        "best_streak": int(doc.get("best_streak") or 0),
        "auto_cycle": bool(doc.get("auto_cycle")),
        "focus_minutes": int(
            doc.get("focus_minutes") or DEFAULT_MINUTES["focus"]
        ),
        "break_minutes": int(
            doc.get("break_minutes") or DEFAULT_MINUTES["break"]
        ),
        "context": doc.get("context"),
    }


def _new_phase_values(
    *,
    mode: str,
    duration_minutes: int,
    start: datetime,
    phase_id: str | None = None,
) -> dict:
    return {
        "phase_id": phase_id or uuid4().hex,
        "mode": mode,
        "state": "running",
        "duration_minutes": duration_minutes,
        "end_at": start + timedelta(minutes=duration_minutes),
        "remaining_seconds": 0,
    }


def _record_request(
    db: Database,
    team: str,
    owner: ObjectId,
    request_id: str,
    args: dict,
    session_id: str,
    result: dict,
) -> None:
    key = _request_id(team, owner, request_id)
    db.slack_pomodoro_requests.update_one(
        {"_id": key},
        {
            "$setOnInsert": {
                "team": team,
                "account_id": owner,
                "request_id": request_id,
                "arguments": args,
                "session_id": session_id,
                "result": result,
            }
        },
        upsert=True,
    )


def _replay_start(
    db: Database,
    team: str,
    owner: ObjectId,
    request_id: str,
    args: dict,
    stamp: datetime,
    timezone: str | None,
) -> dict | None:
    key = _request_id(team, owner, request_id)
    request = db.slack_pomodoro_requests.find_one({"_id": key})
    if request is None:
        doc = db.slack_pomodoros.find_one({"_id": _timer_id(team, owner)})
        if (
            doc is not None
            and doc.get("request_id") == request_id
            and doc.get("request_args") == args
        ):
            return public_timer(doc, stamp, timezone=timezone)
        return None
    if request.get("arguments") != args:
        raise SlackPomodoroError(
            "This request is already used for a different start."
        )
    current = db.slack_pomodoros.find_one({"_id": _timer_id(team, owner)})
    if current is not None and current.get("session_id") == request.get("session_id"):
        return public_timer(current, stamp, timezone=timezone)
    return request.get("result") or {"state": "empty"}


def _next_phase_args(
    session_id: str,
    phase_id: str,
    revision: int,
    mode: str,
) -> dict:
    return {
        "action": "next_phase",
        "session": session_id,
        "phase": phase_id,
        "revision": revision,
        "mode": mode,
    }


def _next_phase_receipt_matches(
    args: object,
    session_id: str,
    phase_id: str,
    revision: int,
    mode: str | None,
) -> bool:
    if not isinstance(args, dict):
        return False
    stored_mode = args.get("mode")
    return (
        args.get("action") == "next_phase"
        and args.get("session") == session_id
        and args.get("phase") == phase_id
        and args.get("revision") == revision
        and stored_mode in ("focus", "break")
        and (mode is None or stored_mode == mode)
    )


def _completed_phase_mode(
    doc: dict | None,
    session_id: str,
    phase_id: str,
) -> str | None:
    if doc is None:
        return None
    if (
        doc.get("session_id") == session_id
        and doc.get("phase_id") == phase_id
        and doc.get("mode") in ("focus", "break")
    ):
        return str(doc["mode"])
    candidates: list[object] = []
    if isinstance(doc.get("last_completed"), dict):
        candidates.append(doc["last_completed"])
    if isinstance(doc.get("completed_phases"), list):
        candidates.extend(doc["completed_phases"])
    for entry in reversed(candidates):
        if (
            isinstance(entry, dict)
            and entry.get("session_id") == session_id
            and entry.get("phase_id") == phase_id
            and entry.get("mode") in ("focus", "break")
        ):
            return str(entry["mode"])
    return None


def normalize_context_label(value: object) -> str:
    if not isinstance(value, str) or "\n" in value or "\r" in value:
        raise SlackPomodoroError(LABEL_ERROR)
    label = value.strip()
    if not label or len(label) > MAX_LABEL_LENGTH:
        raise SlackPomodoroError(LABEL_ERROR)
    return label


def normalize_timer_context(
    db: Database,
    owner: ObjectId,
    context: object,
) -> dict | None:
    if context is None:
        return None
    if not isinstance(context, dict):
        raise SlackPomodoroError("Timer context must be an object.")
    kind = context.get("kind")
    if kind == "personal_task":
        if set(context) != {"kind", "task_id"}:
            raise SlackPomodoroError("Choose a valid timer context.")
        task_id = context.get("task_id")
        if not isinstance(task_id, str) or not ObjectId.is_valid(task_id):
            raise SlackPomodoroError("Choose a valid personal task.")
        row = get_personal(db, owner, task_id)
        if (
            row is None
            or row[1].get("scope") != "personal"
            or row[1].get("user_id") != owner
        ):
            raise SlackPomodoroError("That personal task is unavailable.")
        return {"kind": "personal_task", "task_id": task_id}
    if kind == "label":
        if set(context) != {"kind", "label"}:
            raise SlackPomodoroError("Choose a valid timer context.")
        return {
            "kind": "label",
            "label": normalize_context_label(context.get("label")),
        }
    raise SlackPomodoroError("Choose a valid timer context.")


def resolve_timer_context_label(
    db: Database,
    owner: ObjectId,
    timer: dict,
) -> str | None:
    context = timer.get("context") if isinstance(timer, dict) else None
    if not isinstance(context, dict):
        return None
    kind = context.get("kind")
    if kind == "personal_task":
        task_id = context.get("task_id")
        if not isinstance(task_id, str) or not ObjectId.is_valid(task_id):
            return TASK_CONTEXT_UNAVAILABLE
        row = get_personal(db, owner, task_id)
        if (
            row is None
            or row[1].get("scope") != "personal"
            or row[1].get("user_id") != owner
        ):
            return TASK_CONTEXT_UNAVAILABLE
        title = row[0].get("title")
        if isinstance(title, str) and title:
            return title
        return TASK_CONTEXT_UNAVAILABLE
    if kind == "label":
        label = context.get("label")
        return label if isinstance(label, str) and label else None
    return None


def start(
    db: Database,
    team: str,
    owner: ObjectId,
    user: str,
    request_id: str,
    mode: str,
    minutes: int | None,
    now: datetime,
    *,
    context: dict | None = None,
) -> dict:
    if (
        not isinstance(team, str)
        or not team
        or not isinstance(user, str)
        or not user
        or not isinstance(owner, ObjectId)
    ):
        raise SlackPomodoroError("Verified Slack owner and team are required.")
    if (
        not isinstance(request_id, str)
        or not request_id
        or len(request_id) > MAX_REQUEST_LENGTH
    ):
        raise SlackPomodoroError("The timer request could not be identified.")
    normalized_mode = normalize_mode(mode)
    normalized_minutes = normalize_minutes(minutes)
    normalized_context = normalize_timer_context(db, owner, context)
    duration = normalized_minutes or DEFAULT_MINUTES[normalized_mode]
    args = {"mode": normalized_mode, "minutes": normalized_minutes}
    if normalized_context is not None:
        args["context"] = normalized_context
    stamp = _stamp(now)
    ensure_pomodoro_indexes(db)
    zone_name = saved_timezone(db, owner)
    replay = _replay_start(
        db, team, owner, request_id, args, stamp, zone_name
    )
    if replay is not None:
        return replay
    reconcile_due(db, team, owner, stamp)
    timer_id = _timer_id(team, owner)
    existing = db.slack_pomodoros.find_one({"_id": timer_id})
    if existing is not None and existing.get("state") in ("running", "paused"):
        if (
            existing.get("request_id") == request_id
            and existing.get("request_args") == args
        ):
            return public_timer(existing, stamp, timezone=zone_name)
        raise SlackPomodoroError(ALREADY_ACTIVE_ERROR)
    session_id = uuid4().hex
    revision = int(existing.get("revision") or 0) + 1 if existing else 0
    streak = int(existing.get("streak") or 0) if existing else 0
    best_streak = int(existing.get("best_streak") or 0) if existing else 0
    focus_minutes = int(
        (existing or {}).get("focus_minutes") or DEFAULT_MINUTES["focus"]
    )
    break_minutes = int(
        (existing or {}).get("break_minutes") or DEFAULT_MINUTES["break"]
    )
    document = {
        "_id": timer_id,
        "team": team,
        "account_id": owner,
        "recipient": user,
        "request_id": request_id,
        "request_args": args,
        "session_id": session_id,
        "revision": revision,
        "streak": streak,
        "best_streak": best_streak,
        "auto_cycle": False,
        "focus_minutes": focus_minutes,
        "break_minutes": break_minutes,
        "context": normalized_context,
        "last_completed": None,
        "created_at": stamp,
        "updated_at": stamp,
        **_new_phase_values(
            mode=normalized_mode,
            duration_minutes=duration,
            start=stamp,
        ),
    }
    if existing is None:
        try:
            db.slack_pomodoros.insert_one(document)
        except DuplicateKeyError:
            current = db.slack_pomodoros.find_one({"_id": timer_id})
            if (
                current is not None
                and current.get("request_id") == request_id
                and current.get("request_args") == args
            ):
                return public_timer(current, stamp, timezone=zone_name)
            raise SlackPomodoroError(ALREADY_ACTIVE_ERROR) from None
    else:
        fields = {
            key: value
            for key, value in document.items()
            if key != "_id"
        }
        updated = db.slack_pomodoros.find_one_and_update(
            {
                "_id": timer_id,
                "state": existing.get("state"),
                "revision": existing.get("revision"),
            },
            {"$set": fields},
            return_document=ReturnDocument.AFTER,
        )
        if updated is None:
            current = db.slack_pomodoros.find_one({"_id": timer_id})
            if current is not None and current.get("state") in (
                "running",
                "paused",
            ):
                raise SlackPomodoroError(ALREADY_ACTIVE_ERROR)
            raise SlackPomodoroError(STALE_TIMER_ERROR)
        document = updated
    result = public_timer(document, stamp, timezone=zone_name)
    _record_request(
        db,
        team,
        owner,
        request_id,
        args,
        session_id,
        result,
    )
    from slack_bot import delivery

    delivery.sync_pomodoro_job(db, document, now=stamp)
    return result


def start_next_phase(
    db: Database,
    team: str,
    owner: ObjectId,
    user: str,
    session_id: str,
    phase_id: str,
    revision: int,
    request_id: str,
    now: datetime,
) -> dict:
    if (
        not isinstance(team, str)
        or not team
        or not isinstance(user, str)
        or not user
        or not isinstance(owner, ObjectId)
    ):
        raise SlackPomodoroError("Verified Slack owner and team are required.")
    if (
        not isinstance(request_id, str)
        or not request_id
        or len(request_id) > MAX_REQUEST_LENGTH
    ):
        raise SlackPomodoroError("The timer request could not be identified.")
    if (
        not isinstance(session_id, str)
        or not session_id
        or not isinstance(phase_id, str)
        or not phase_id
        or type(revision) is not int
        or revision < 0
    ):
        raise SlackPomodoroError(STALE_TIMER_ERROR)

    stamp = _stamp(now)
    ensure_pomodoro_indexes(db)
    zone_name = saved_timezone(db, owner)
    timer_id = _timer_id(team, owner)
    document = db.slack_pomodoros.find_one({"_id": timer_id})
    source_mode = _completed_phase_mode(
        document, session_id, phase_id
    )
    expected_next_mode = (
        ("break" if source_mode == "focus" else "focus")
        if source_mode is not None
        else None
    )
    request_key = _request_id(team, owner, request_id)
    receipt = db.slack_pomodoro_requests.find_one({"_id": request_key})
    if receipt is not None:
        stored_args = receipt.get("arguments")
        if not _next_phase_receipt_matches(
            stored_args,
            session_id,
            phase_id,
            revision,
            expected_next_mode,
        ):
            raise SlackPomodoroError(
                "This request is already used for a different timer action."
            )
        stored_result = receipt.get("result")
        if isinstance(stored_result, dict):
            return stored_result
        if document is not None and document.get(
            "session_id"
        ) == receipt.get("session_id"):
            return public_timer(document, stamp, timezone=zone_name)
        return {"state": "empty"}
    if (
        document is not None
        and document.get("request_id") == request_id
        and _next_phase_receipt_matches(
            document.get("request_args"),
            session_id,
            phase_id,
            revision,
            expected_next_mode,
        )
    ):
        return public_timer(document, stamp, timezone=zone_name)

    current = reconcile_due(db, team, owner, stamp)
    if (
        current is None
        or current.get("state") != "completed"
        or current.get("team") != team
        or current.get("account_id") != owner
        or current.get("session_id") != session_id
        or current.get("phase_id") != phase_id
        or current.get("revision") != revision
    ):
        raise SlackPomodoroError(STALE_TIMER_ERROR)

    current_mode = normalize_mode(current.get("mode") or "focus")
    next_mode = "break" if current_mode == "focus" else "focus"
    duration = int(
        current.get(f"{next_mode}_minutes")
        or DEFAULT_MINUTES[next_mode]
    )
    args = _next_phase_args(
        session_id, phase_id, revision, next_mode
    )
    fields = {
        **_new_phase_values(
            mode=next_mode,
            duration_minutes=duration,
            start=stamp,
        ),
        "auto_cycle": False,
        "request_id": request_id,
        "request_args": args,
        "updated_at": stamp,
    }
    updated = db.slack_pomodoros.find_one_and_update(
        {
            "_id": current.get("_id"),
            "team": team,
            "account_id": owner,
            "state": "completed",
            "session_id": session_id,
            "phase_id": phase_id,
            "revision": revision,
        },
        {"$set": fields, "$inc": {"revision": 1}},
        return_document=ReturnDocument.AFTER,
    )
    if updated is None:
        receipt = db.slack_pomodoro_requests.find_one(
            {"_id": request_key}
        )
        if receipt is not None:
            if receipt.get("arguments") != args:
                raise SlackPomodoroError(
                    "This request is already used for a different timer action."
                )
            stored_result = receipt.get("result")
            if isinstance(stored_result, dict):
                return stored_result
        latest = db.slack_pomodoros.find_one({"_id": timer_id})
        if (
            latest is not None
            and latest.get("request_id") == request_id
            and latest.get("request_args") == args
        ):
            return public_timer(latest, stamp, timezone=zone_name)
        raise SlackPomodoroError(STALE_TIMER_ERROR)

    result = public_timer(updated, stamp, timezone=zone_name)
    _record_request(
        db,
        team,
        owner,
        request_id,
        args,
        session_id,
        result,
    )
    from slack_bot import delivery

    delivery.cancel_pomodoro_jobs(
        db,
        team=team,
        account=owner,
        now=stamp,
    )
    delivery.sync_pomodoro_job(db, updated, now=stamp)
    return result


def peek_timer(
    db: Database,
    team: str,
    owner: ObjectId,
    *,
    now: datetime | None = None,
    timezone: str | None = None,
) -> dict:
    doc = db.slack_pomodoros.find_one(
        {"team": team, "account_id": owner}
    )
    zone_name = timezone if isinstance(timezone, str) else saved_timezone(db, owner)
    return public_timer(doc, now, timezone=zone_name)


def reconcile_due(
    db: Database,
    team: str,
    owner: ObjectId,
    now: datetime,
) -> dict | None:
    stamp = _stamp(now)
    for _ in range(3):
        doc = db.slack_pomodoros.find_one(
            {"team": team, "account_id": owner}
        )
        if doc is None or doc.get("state") != "running":
            return doc
        end = _doc_end(doc)
        if end is None or end > stamp:
            return doc
        mode = str(doc.get("mode") or "focus")
        streak = int(doc.get("streak") or 0) + (1 if mode == "focus" else 0)
        best = max(int(doc.get("best_streak") or 0), streak)
        last_completed = {
            "session_id": doc.get("session_id"),
            "phase_id": doc.get("phase_id"),
            "mode": mode,
            "completed_at": end,
        }
        changes: dict = {
            "streak": streak,
            "best_streak": best,
            "last_completed": last_completed,
            "remaining_seconds": 0,
            "updated_at": stamp,
        }
        advanced = False
        if doc.get("auto_cycle") is True:
            next_mode = "break" if mode == "focus" else "focus"
            next_minutes = int(
                doc.get(f"{next_mode}_minutes")
                or DEFAULT_MINUTES[next_mode]
            )
            try:
                next_end = end + timedelta(minutes=next_minutes)
            except OverflowError:
                next_end = end
            if next_end > stamp:
                changes.update(
                    _new_phase_values(
                        mode=next_mode,
                        duration_minutes=next_minutes,
                        start=end,
                    )
                )
                changes["auto_cycle"] = True
                advanced = True
        if not advanced:
            changes.update(
                {
                    "state": "completed",
                    "end_at": None,
                    "auto_cycle": False,
                }
            )
        updated = db.slack_pomodoros.find_one_and_update(
            {
                "_id": doc.get("_id"),
                "state": "running",
                "session_id": doc.get("session_id"),
                "phase_id": doc.get("phase_id"),
                "revision": doc.get("revision"),
                "end_at": doc.get("end_at"),
            },
            {
                "$set": changes,
                "$inc": {"revision": 1},
                "$push": {
                    "completed_phases": {
                        "$each": [last_completed],
                        "$slice": -32,
                    }
                },
            },
            return_document=ReturnDocument.AFTER,
        )
        if updated is None:
            continue
        if advanced:
            from slack_bot import delivery

            delivery.sync_pomodoro_job(db, updated, now=stamp)
        return updated
    return db.slack_pomodoros.find_one(
        {"team": team, "account_id": owner}
    )


def get_timer(
    db: Database,
    team: str,
    owner: ObjectId,
    *,
    now: datetime | None = None,
    timezone: str | None = None,
) -> dict:
    stamp = _stamp(now)
    doc = reconcile_due(db, team, owner, stamp)
    zone_name = timezone if isinstance(timezone, str) else saved_timezone(db, owner)
    return public_timer(doc, stamp, timezone=zone_name)


def transition(
    timer: dict,
    action: str,
    now: datetime,
    minutes: int | None = None,
) -> dict:
    if not isinstance(timer, dict):
        raise SlackPomodoroError(NO_TIMER_ERROR)
    stamp = _stamp(now)
    updated = copy.deepcopy(timer)
    state = updated.get("state")
    normalized_action = str(action or "").strip().lower()
    if normalized_action == "pause":
        if state != "running":
            raise SlackPomodoroError(NO_TIMER_ERROR)
        end = _doc_end(updated)
        if end is None:
            raise SlackPomodoroError(STALE_TIMER_ERROR)
        updated.update(
            {
                "state": "paused",
                "remaining_seconds": ceil(
                    max(0.0, (end - stamp).total_seconds())
                ),
                "end_at": None,
                "updated_at": stamp,
            }
        )
    elif normalized_action == "resume":
        if state != "paused":
            raise SlackPomodoroError(NO_TIMER_ERROR)
        remaining = max(0, int(updated.get("remaining_seconds") or 0))
        updated.update(
            {
                "state": "running",
                "end_at": stamp + timedelta(seconds=remaining),
                "remaining_seconds": 0,
                "updated_at": stamp,
            }
        )
    elif normalized_action == "extend":
        if state not in ("running", "paused"):
            raise SlackPomodoroError(NO_TIMER_ERROR)
        extension = normalize_minutes(5 if minutes is None else minutes)
        if extension is None:
            raise SlackPomodoroError(TIMER_ERROR)
        updated["duration_minutes"] = int(
            updated.get("duration_minutes") or 0
        ) + extension
        if state == "running":
            end = _doc_end(updated)
            if end is None:
                raise SlackPomodoroError(STALE_TIMER_ERROR)
            try:
                updated["end_at"] = end + timedelta(minutes=extension)
            except OverflowError:
                raise SlackPomodoroError(TIMER_ERROR) from None
        else:
            updated["remaining_seconds"] = max(
                0, int(updated.get("remaining_seconds") or 0)
            ) + extension * 60
        updated["updated_at"] = stamp
    elif normalized_action == "stop":
        if state not in ("running", "paused"):
            raise SlackPomodoroError(NO_TIMER_ERROR)
        updated.update(
            {
                "state": "stopped",
                "end_at": None,
                "remaining_seconds": 0,
                "streak": 0,
                "auto_cycle": False,
                "last_completed": None,
                "updated_at": stamp,
            }
        )
    elif normalized_action == "restart":
        if state != "completed":
            raise SlackPomodoroError(NO_TIMER_ERROR)
        mode = normalize_mode(updated.get("mode") or "focus")
        duration = normalize_minutes(minutes)
        if duration is None:
            duration = int(
                updated.get("duration_minutes")
                or DEFAULT_MINUTES[mode]
            )
        updated.update(
            _new_phase_values(
                mode=mode,
                duration_minutes=duration,
                start=stamp,
            )
        )
        updated["auto_cycle"] = False
        updated["updated_at"] = stamp
    else:
        raise SlackPomodoroError("Unknown timer action.")
    updated["revision"] = int(timer.get("revision") or 0) + 1
    return updated


def apply_transition(
    db: Database,
    team: str,
    owner: ObjectId,
    action: str,
    *,
    session_id: str,
    phase_id: str,
    revision: int,
    now: datetime,
    minutes: int | None = None,
    timezone: str | None = None,
) -> dict:
    stamp = _stamp(now)
    current = reconcile_due(db, team, owner, stamp)
    if (
        current is None
        or current.get("session_id") != session_id
        or current.get("phase_id") != phase_id
        or current.get("revision") != revision
    ):
        raise SlackPomodoroError(STALE_TIMER_ERROR)
    next_doc = transition(current, action, stamp, minutes=minutes)
    fields = {
        key: value
        for key, value in next_doc.items()
        if key not in ("_id", "revision")
    }
    updated = db.slack_pomodoros.find_one_and_update(
        {
            "_id": current.get("_id"),
            "team": team,
            "account_id": owner,
            "session_id": session_id,
            "phase_id": phase_id,
            "revision": revision,
        },
        {"$set": fields, "$inc": {"revision": 1}},
        return_document=ReturnDocument.AFTER,
    )
    if updated is None:
        raise SlackPomodoroError(STALE_TIMER_ERROR)
    from slack_bot import delivery

    action_name = str(action).strip().lower()
    occurrence = f"{session_id}:{phase_id}"
    if action_name == "pause":
        delivery.cancel_pomodoro_jobs(
            db,
            team=team,
            account=owner,
            occurrence_key=occurrence,
            now=stamp,
        )
    elif action_name == "stop":
        delivery.cancel_pomodoro_jobs(
            db, team=team, account=owner, now=stamp
        )
    elif updated.get("state") == "running":
        delivery.sync_pomodoro_job(db, updated, now=stamp)
    zone_name = timezone if isinstance(timezone, str) else saved_timezone(db, owner)
    return public_timer(updated, stamp, timezone=zone_name)


def timer_action_value(
    team: str,
    user: str,
    timer: dict,
    *,
    mode: str | None = None,
) -> str:
    payload = {
        "team": team,
        "user": user,
        "session": timer.get("session_id"),
        "phase": timer.get("phase_id"),
        "revision": timer.get("revision"),
    }
    if mode is not None:
        payload["mode"] = normalize_mode(mode)
    return json.dumps(
        payload,
        separators=(",", ":"),
        sort_keys=True,
    )


def parse_timer_action(raw: object) -> dict | None:
    if not isinstance(raw, str) or not raw or len(raw) > 3000:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    team = payload.get("team")
    user = payload.get("user")
    session = payload.get("session")
    phase = payload.get("phase")
    revision = payload.get("revision")
    mode = payload.get("mode")
    has_mode = "mode" in payload
    if (
        not isinstance(team, str)
        or not team
        or not isinstance(user, str)
        or not user
    ):
        return None
    if has_mode and mode not in ("focus", "break"):
        return None
    if (
        isinstance(session, str)
        and session
        and isinstance(phase, str)
        and phase
        and type(revision) is int
        and revision >= 0
    ):
        parsed = {
            "team": team,
            "user": user,
            "session_id": session,
            "phase_id": phase,
            "revision": revision,
        }
    elif (
        has_mode
        and session is None
        and phase is None
        and revision is None
    ):
        parsed = {
            "team": team,
            "user": user,
            "session_id": None,
            "phase_id": None,
            "revision": None,
        }
    else:
        return None
    if has_mode:
        parsed["mode"] = mode
    return parsed


def _timer_metadata(timer: dict, team: str, user: str) -> str:
    return json.dumps(
        {
            "team": team,
            "user": user,
            "session": timer.get("session_id"),
            "phase": timer.get("phase_id"),
            "revision": timer.get("revision"),
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def parse_timer_metadata(raw: object) -> dict | None:
    return parse_timer_action(raw)


def parse_label_timer_metadata(raw: object) -> dict | None:
    if not isinstance(raw, str) or not raw or len(raw) > MAX_PRIVATE_METADATA:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict) or set(payload) != {
        "team",
        "user",
        "request_id",
    }:
        return None
    team = payload.get("team")
    user = payload.get("user")
    request_id = payload.get("request_id")
    if (
        not isinstance(team, str)
        or not team
        or not isinstance(user, str)
        or not user
        or not isinstance(request_id, str)
        or not request_id
        or len(request_id) > MAX_REQUEST_LENGTH
    ):
        return None
    return {"team": team, "user": user, "request_id": request_id}


def start_label_modal_view(
    team: str,
    user: str,
    request_id: str,
    label: str,
) -> dict:
    metadata = json.dumps(
        {
            "team": team,
            "user": user,
            "request_id": request_id,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    if len(metadata) > MAX_PRIVATE_METADATA:
        raise SlackPomodoroError(
            "This form is too large. Start a new timer and try again."
        )
    initial = label[:MAX_LABEL_LENGTH]
    return {
        "type": "modal",
        "callback_id": MODAL_START_LABEL_TIMER,
        "private_metadata": metadata,
        "title": {"type": "plain_text", "text": "Start focus"},
        "submit": {"type": "plain_text", "text": "Start focus"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "input",
                "block_id": LABEL_BLOCK_ID,
                "label": {"type": "plain_text", "text": "Focus note"},
                "hint": {
                    "type": "plain_text",
                    "text": (
                        "The selected message was longer than 100 characters, "
                        "so this label was shortened. Edit it before starting."
                    ),
                },
                "element": {
                    "type": "plain_text_input",
                    "action_id": LABEL_ACTION_ID,
                    "max_length": MAX_LABEL_LENGTH,
                    "initial_value": initial,
                },
            }
        ],
    }


def submitted_label(view: object) -> str:
    value = _submitted(view, LABEL_BLOCK_ID, LABEL_ACTION_ID).get("value")
    return value if isinstance(value, str) else ""


def _submitted(view: object, block_id: str, action_id: str) -> dict:
    if not isinstance(view, dict):
        return {}
    try:
        value = view["state"]["values"][block_id][action_id]
    except (KeyError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def cycle_modal_view(team: str, user: str, timer: dict) -> dict:
    # A checkbox keeps the opt-in explicit and easy to scan.
    checkbox = {
        "type": "checkboxes",
        "action_id": CYCLE_ENABLED_ACTION_ID,
        "options": [
            {
                "text": {
                    "type": "plain_text",
                    "text": "Enable automatic focus and break cycling",
                },
                "value": "enabled",
            }
        ],
    }
    if timer.get("auto_cycle"):
        checkbox["initial_options"] = checkbox["options"]
    return {
        "type": "modal",
        "callback_id": MODAL_CONFIGURE_CYCLE,
        "private_metadata": _timer_metadata(timer, team, user),
        "title": {"type": "plain_text", "text": "Auto-cycle"},
        "submit": {"type": "plain_text", "text": "Save"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "input",
                "block_id": CYCLE_BLOCK_ID,
                "label": {"type": "plain_text", "text": "Auto-cycle"},
                "optional": True,
                "element": checkbox,
            },
            {
                "type": "input",
                "block_id": "pomodoro_focus_minutes_block",
                "label": {"type": "plain_text", "text": "Focus minutes"},
                "element": {
                    "type": "plain_text_input",
                    "action_id": FOCUS_MINUTES_ACTION_ID,
                    "initial_value": str(
                        timer.get("focus_minutes")
                        or DEFAULT_MINUTES["focus"]
                    ),
                },
            },
            {
                "type": "input",
                "block_id": "pomodoro_break_minutes_block",
                "label": {"type": "plain_text", "text": "Break minutes"},
                "element": {
                    "type": "plain_text_input",
                    "action_id": BREAK_MINUTES_ACTION_ID,
                    "initial_value": str(
                        timer.get("break_minutes")
                        or DEFAULT_MINUTES["break"]
                    ),
                },
            },
        ],
    }


def submitted_cycle_fields(view: object) -> tuple[bool, str, str]:
    enabled_data = _submitted(
        view, CYCLE_BLOCK_ID, CYCLE_ENABLED_ACTION_ID
    )
    selected = enabled_data.get("selected_options")
    enabled = isinstance(selected, list) and any(
        isinstance(option, dict) and option.get("value") == "enabled"
        for option in selected
    )
    focus = _submitted(
        view, "pomodoro_focus_minutes_block", FOCUS_MINUTES_ACTION_ID
    ).get("value")
    pause = _submitted(
        view, "pomodoro_break_minutes_block", BREAK_MINUTES_ACTION_ID
    ).get("value")
    return (
        enabled,
        focus if isinstance(focus, str) else "",
        pause if isinstance(pause, str) else "",
    )


def configure_auto_cycle(
    timer: dict,
    *,
    enabled: bool,
    focus_minutes: int,
    break_minutes: int,
    now: datetime,
) -> dict:
    if not isinstance(enabled, bool):
        raise SlackPomodoroError("Choose whether auto-cycle is on or off.")
    if timer.get("state") not in ("running", "paused"):
        raise SlackPomodoroError(NO_TIMER_ERROR)
    focus = normalize_minutes(focus_minutes)
    pause = normalize_minutes(break_minutes)
    if focus is None or pause is None:
        raise SlackPomodoroError(TIMER_ERROR)
    updated = copy.deepcopy(timer)
    updated.update(
        {
            "auto_cycle": enabled,
            "focus_minutes": focus,
            "break_minutes": pause,
            "updated_at": _stamp(now),
            "revision": int(timer.get("revision") or 0) + 1,
        }
    )
    return updated


def apply_auto_cycle(
    db: Database,
    team: str,
    owner: ObjectId,
    *,
    session_id: str,
    phase_id: str,
    revision: int,
    enabled: bool,
    focus_minutes: int,
    break_minutes: int,
    now: datetime,
    timezone: str | None = None,
) -> dict:
    stamp = _stamp(now)
    current = reconcile_due(db, team, owner, stamp)
    if (
        current is None
        or current.get("session_id") != session_id
        or current.get("phase_id") != phase_id
        or current.get("revision") != revision
    ):
        raise SlackPomodoroError(STALE_TIMER_ERROR)
    next_doc = configure_auto_cycle(
        current,
        enabled=enabled,
        focus_minutes=focus_minutes,
        break_minutes=break_minutes,
        now=stamp,
    )
    fields = {
        key: value
        for key, value in next_doc.items()
        if key not in ("_id", "revision")
    }
    updated = db.slack_pomodoros.find_one_and_update(
        {
            "_id": current.get("_id"),
            "team": team,
            "account_id": owner,
            "session_id": session_id,
            "phase_id": phase_id,
            "revision": revision,
        },
        {"$set": fields, "$inc": {"revision": 1}},
        return_document=ReturnDocument.AFTER,
    )
    if updated is None:
        raise SlackPomodoroError(STALE_TIMER_ERROR)
    if updated.get("state") == "running":
        from slack_bot import delivery

        delivery.sync_pomodoro_job(db, updated, now=stamp)
    zone_name = timezone if isinstance(timezone, str) else saved_timezone(db, owner)
    return public_timer(updated, stamp, timezone=zone_name)


def _format_duration(seconds: int) -> str:
    minutes, remainder = divmod(max(0, int(seconds)), 60)
    return f"{minutes}m {remainder:02d}s"


def timer_blocks(
    timer: dict,
    *,
    team: str,
    user: str,
    home: bool = False,
    context_label: str | None = None,
) -> list[dict]:
    state = timer.get("state")
    blocks: list[dict] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": "Pomodoro timer"},
        }
    ]
    if state == "empty":
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        "No timer is active.\n"
                        "Use `/pbot focus [minutes]`, `/pbot break [minutes]`, "
                        "or the **Start Pomodoro** message shortcut."
                    ),
                },
            }
        )
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Start focus"},
                        "action_id": ACTION_START_TIMER,
                        "value": timer_action_value(
                            team, user, timer, mode="focus"
                        ),
                        "style": "primary",
                    },
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Start break"},
                        "action_id": ACTION_START_TIMER,
                        "value": timer_action_value(
                            team, user, timer, mode="break"
                        ),
                    },
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Refresh"},
                        "action_id": ACTION_TIMER_REFRESH,
                        "value": timer_action_value(team, user, timer),
                    },
                ],
            }
        )
        return blocks
    mode = str(timer.get("mode") or "focus").title()
    remaining = _format_duration(int(timer.get("remaining_seconds") or 0))
    lines = [
        f"*{mode}* is *{state}*.",
        f"Remaining (snapshot): {remaining} ({int(timer.get('duration_minutes') or 0)} min phase).",
    ]
    if timer.get("local_end_at"):
        lines.append(
            f"Scheduled end: {timer['local_end_at']} ({timer.get('timezone')})"
        )
    elif timer.get("end_at"):
        lines.append(f"Scheduled end (UTC): {timer['end_at']}")
    lines.append(
        f"Streak: {timer.get('streak', 0)} · Best: {timer.get('best_streak', 0)}"
    )
    lines.append(
        f"Auto-cycle: {'on' if timer.get('auto_cycle') else 'off'} "
        f"({timer.get('focus_minutes', 30)} focus / "
        f"{timer.get('break_minutes', 5)} break min)"
    )
    context = timer.get("context")
    if isinstance(context, dict) and context_label:
        if context.get("kind") == "personal_task":
            if context_label == TASK_CONTEXT_UNAVAILABLE:
                lines.append(f"Focus task: {TASK_CONTEXT_UNAVAILABLE}")
            else:
                lines.append(
                    f"Focus task: *{escape_slack_text(context_label)}*"
                )
        elif context.get("kind") == "label":
            lines.append(f"Focus note: {escape_slack_text(context_label)}")
    blocks.append(
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "\n".join(lines)},
        }
    )
    action_value = timer_action_value(team, user, timer)
    elements = []
    if state == "running":
        elements.extend(
            [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Pause"},
                    "action_id": ACTION_PAUSE_TIMER,
                    "value": action_value,
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Extend +5"},
                    "action_id": ACTION_EXTEND_TIMER,
                    "value": action_value,
                },
            ]
        )
    elif state == "paused":
        elements.extend(
            [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Resume"},
                    "action_id": ACTION_RESUME_TIMER,
                    "value": action_value,
                    "style": "primary",
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Extend +5"},
                    "action_id": ACTION_EXTEND_TIMER,
                    "value": action_value,
                },
            ]
        )
    elif state == "completed":
        completed_mode = "focus" if timer.get("mode") != "break" else "break"
        next_mode = "break" if completed_mode == "focus" else "focus"
        next_label = "Start break" if next_mode == "break" else "Start focus"
        elements.append(
            {
                "type": "button",
                "text": {"type": "plain_text", "text": next_label},
                "action_id": ACTION_NEXT_PHASE_TIMER,
                "value": action_value,
                "style": "primary",
            }
        )
        elements.append(
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Restart"},
                "action_id": ACTION_RESTART_TIMER,
                "value": action_value,
            }
        )
    if state == "stopped":
        elements.extend(
            [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Start focus"},
                    "action_id": ACTION_START_TIMER,
                    "value": timer_action_value(
                        team, user, timer, mode="focus"
                    ),
                    "style": "primary",
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Start break"},
                    "action_id": ACTION_START_TIMER,
                    "value": timer_action_value(
                        team, user, timer, mode="break"
                    ),
                },
            ]
        )
    if state in ("running", "paused"):
        elements.append(
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Auto-cycle"},
                "action_id": ACTION_AUTO_CYCLE_TIMER,
                "value": action_value,
            }
        )
        elements.append(
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Stop"},
                "action_id": ACTION_STOP_TIMER,
                "value": action_value,
                "style": "danger",
            }
        )
    elements.append(
        {
            "type": "button",
            "text": {"type": "plain_text", "text": "Refresh"},
            "action_id": ACTION_TIMER_REFRESH,
            "value": action_value,
        }
    )
    if elements:
        blocks.append({"type": "actions", "elements": elements[:5]})
    if (
        isinstance(context, dict)
        and context.get("kind") == "personal_task"
    ):
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {
                            "type": "plain_text",
                            "text": "Return to task",
                        },
                        "action_id": ACTION_RETURN_TO_TASK_TIMER,
                        "value": action_value,
                    }
                ],
            }
        )
    if home:
        blocks.append(
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": "Use `/pbot timer` to refresh this private timer card.",
                    }
                ],
            }
        )
    return blocks
