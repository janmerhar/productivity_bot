import logging
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime, timedelta
from threading import Event
from typing import Annotated, Literal
from uuid import uuid4

from cryptography.fernet import InvalidToken
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field
from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import PyMongoError

from mcp_tools import pomodoro_jobs
from mcp_tools.account import todo_account
from mcp_tools.auth import Identity
from mcp_tools.common import CREATE, DESTRUCTIVE, READ, RequestId, UPDATE
from mcp_tools.events import active_subscription, pomodoro_completed_event
from mcp_tools.pomodoro_state import (
    MAX_PENDING,
    RETAIN_TERMINAL,
    _save_start,
    change_timer,
    phase,
    phase_query,
    public_timer,
    reconcile,
    replay_start,
)
from mcp_tools.reminder_delivery import (
    RETRY_DELAYS,
    delete_subscription,
    retry_delay,
    send_delivery,
)
from mcp_tools.time_utils import stored_time, utc_now as _now
from schemas.pomodoro import Pomodoro


logger = logging.getLogger(__name__)
Mode = Literal["focus", "break"]
PomodoroMode = Annotated[Mode, Field(description="Phase type: focus or break.")]
_POSITIVE_MINUTES_DESCRIPTION = "Positive whole minutes; defaults are 30 for focus and 5 for break."
PositiveMinutes = Annotated[
    int,
    Field(strict=True, gt=0, description=_POSITIVE_MINUTES_DESCRIPTION),
]
OptionalPositiveMinutes = Annotated[
    PositiveMinutes | None, Field(description=_POSITIVE_MINUTES_DESCRIPTION),
]
ExtendMinutes = Annotated[
    int, Field(strict=True, ge=1, le=240, description="Whole minutes to add, from 1 to 240."),
]


def bind_subscription(db: Database, owner, now: datetime) -> dict:
    try:
        subscription = active_subscription(db, owner, now, name="pomodoro.completed")
    except (RuntimeError, ValueError):
        raise ToolError(
            "Pomodoro monitoring is unavailable. No timer was started or changed. "
            "Tell the user notifications are unavailable in this chat right now and try again later. "
            "Do not claim it succeeded."
        ) from None
    if subscription:
        return {"subscription_id": subscription["_id"], "generation": subscription["generation"]}
    raise ToolError(
        "No timer was started or changed because ChatGPT is not monitoring pomodoro.completed in this chat. "
        "Tell the user notifications are not active and offer to enable pomodoro.completed monitoring here. "
        "If they agree and you can subscribe to events in this conversation, subscribe to pomodoro.completed "
        'and retry. Otherwise ask the user to say "Monitor my Pomodoro completion in this chat", then retry. '
        "Do not claim it succeeded."
    )


def deliver_pomodoros(
    db: Database, now: datetime | None, send: Callable[[dict, dict], int],
    *, stop: Event | None = None, now_fn: Callable[[], datetime] | None = None,
) -> int:
    clock = now_fn or _now
    cutoff = now or clock()
    due = db.mcp_pomodoros.find({"state": "running", "end_at": {"$lte": cutoff}}).sort("end_at", 1).limit(50)
    for item in due:
        if stop and stop.is_set():
            return 0
        try:
            reconcile(db, item, now or clock())
        except (PyMongoError, ToolError) as exc:
            logger.warning("Pomodoro completion unavailable category=%s; retrying next scan", type(exc).__name__)
    attempted = 0
    for _ in range(50):
        if stop and stop.is_set():
            break
        stamp = now or clock()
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
            subscription = active_subscription(db, item["_id"], now or clock(), name="pomodoro.completed")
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
                    **match, "next_attempt_at": {"$gt": now or clock()},
                }}}, {"$inc": {"notifications.$.attempts": 1}},
            )
            if not ready:
                continue
        except (PyMongoError, InvalidToken, RuntimeError, ValueError) as exc:
            logger.warning("Pomodoro verification unavailable category=%s; deferring notification", type(exc).__name__)
            continue
        attempted += 1
        status = send_delivery(send, subscription, lambda: pomodoro_completed_event(notification))
        delay = retry_delay(status, attempt)
        changes = {"notifications.$.claim_token": None}
        if 200 <= status < 300:
            changes["notifications.$.state"] = "accepted"
        elif delay is not None:
            changes["notifications.$.next_attempt_at"] = (now or clock()) + delay
        else:
            changes["notifications.$.state"] = "failed"
            logger.warning("Pomodoro notification failed status=%d attempt=%d", status, attempt + 1)
        outcome = db.mcp_pomodoros.update_one(claim, {"$set": changes})
        if outcome.matched_count and status == 410:
            delete_subscription(db.mcp_pomodoro_subscriptions, item["_id"], subscription)
    return attempted


def register_pomodoro_tools(
    mcp: FastMCP, db: Database, current_identity: Callable[[], Identity],
    *, discord_db: Database | None = None,
) -> None:
    @contextmanager
    def account(*, write=False, create=False):
        with todo_account(
            current_identity, db, discord_db, write=write, create=create,
            unavailable="Pomodoro database unavailable.",
        ) as (storage_db, owner_key, owner):
            now = _now()
            now = now.replace(microsecond=now.microsecond // 1000 * 1000)
            yield storage_db, owner_key, owner, now

    @mcp.tool(title="Start Pomodoro", annotations=CREATE)
    def start_pomodoro(
        request_id: RequestId, mode: PomodoroMode = "focus",
        duration_minutes: OptionalPositiveMinutes = None,
    ) -> Pomodoro:
        """Start a personal timer (focus 30 minutes, break 5). One running or paused session
        per account. Generate a fresh UUID request_id; reuse it only to retry the same start.
        For linked Discord accounts, the timer is shared with Discord and completion is sent
        by Discord DM; otherwise start requires an active pomodoro.completed subscription in this
        chat. If monitoring is missing, no timer starts; tell the user notifications are not active,
        offer to enable pomodoro.completed in this chat, and retry once subscribed.
        """
        with account(write=True, create=True) as (storage_db, owner_key, owner, now):
            if isinstance(owner_key, int):
                return pomodoro_jobs.start_linked(
                    storage_db, db, owner_key, owner,
                    request_id=request_id, mode=mode,
                    duration_minutes=duration_minutes, now=now,
                )
            args = {"mode": mode, "duration_minutes": duration_minutes}
            old = storage_db.mcp_pomodoros.find_one({"_id": owner})
            replay = replay_start(storage_db, owner, request_id, args, old)
            if replay is not None:
                return replay
            try:
                old = reconcile(storage_db, old, now, fail_on_conflict=True)
            except ToolError:
                current = storage_db.mcp_pomodoros.find_one({"_id": owner})
                replay = replay_start(storage_db, owner, request_id, args, current)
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
                "binding": bind_subscription(storage_db, owner, now),
            }
            result = public_timer(item, now)
            item["request"] = {
                "request_id": request_id,
                "arguments": args,
                "result": result.model_dump(),
            }
            if _save_start(storage_db, owner, old, item):
                return result
            current = storage_db.mcp_pomodoros.find_one({"_id": owner})
            replay = replay_start(storage_db, owner, request_id, args, current)
            if replay is not None:
                return replay
            raise ToolError("Timer changed. Refresh and retry.")

    @mcp.tool(title="Get Pomodoro", annotations=READ)
    def get_pomodoro() -> Pomodoro:
        """Inspect your personal timer, reconciling an elapsed phase. Paused time does not
        elapse. Linked Discord accounts reflect the shared timer and Discord delivery state.
        """
        with account() as (storage_db, owner_key, owner, now):
            if isinstance(owner_key, int):
                return pomodoro_jobs.get_linked(storage_db, owner_key, owner, now)
            item = storage_db.mcp_pomodoros.find_one({"_id": owner}) if owner else None
            return public_timer(reconcile(storage_db, item, now), now)

    def controlled(storage_db, owner, now, states):
        original = storage_db.mcp_pomodoros.find_one({"_id": owner}) if owner else None
        item = reconcile(storage_db, original, now, fail_on_conflict=True)
        if not item or item["state"] not in states:
            raise ToolError("No timer in the required state. Refresh your timer status.")
        if item["session_id"] != original["session_id"] or item["phase_id"] != original["phase_id"]:
            raise ToolError("Timer changed. Refresh and retry.")
        return item

    @mcp.tool(title="Pause Pomodoro", annotations=UPDATE)
    def pause_pomodoro() -> Pomodoro:
        """Pause a running timer to keep its remaining time and current streak until resumed."""
        with account(write=True) as (storage_db, owner_key, owner, now):
            if isinstance(owner_key, int):
                return pomodoro_jobs.pause_linked(storage_db, owner_key, owner, now)
            item = controlled(storage_db, owner, now, ("running",))
            remaining = (stored_time(item["end_at"]) - now).total_seconds()
            return public_timer(change_timer(storage_db, item, {
                "state": "paused", "remaining_seconds": remaining, "end_at": None,
            }), now)

    @mcp.tool(title="Resume Pomodoro", annotations=UPDATE)
    def resume_pomodoro() -> Pomodoro:
        """Resume your paused timer from its saved remaining time. Unlinked accounts require
        active pomodoro.completed monitoring; if missing, nothing changes, so tell the user
        notifications are not active, offer to enable pomodoro.completed in this chat, and retry
        once subscribed.
        """
        with account(write=True) as (storage_db, owner_key, owner, now):
            if isinstance(owner_key, int):
                return pomodoro_jobs.resume_linked(storage_db, owner_key, owner, now)
            item = controlled(storage_db, owner, now, ("paused",))
            return public_timer(change_timer(storage_db, item, {
                "state": "running", "end_at": now + timedelta(seconds=item["remaining_seconds"]),
                "remaining_seconds": 0,
                "binding": bind_subscription(storage_db, owner, now),
            }), now)

    @mcp.tool(title="Extend Pomodoro", annotations=UPDATE)
    def extend_pomodoro(minutes: ExtendMinutes = 5) -> Pomodoro:
        """Add 1–240 whole minutes to your running timer; default five minutes."""
        with account(write=True) as (storage_db, owner_key, owner, now):
            if isinstance(owner_key, int):
                return pomodoro_jobs.extend_linked(
                    storage_db, owner_key, owner, now, minutes=minutes,
                )
            item = controlled(storage_db, owner, now, ("running",))
            try:
                end = stored_time(item["end_at"]) + timedelta(minutes=minutes)
            except OverflowError:
                raise ToolError("Duration is too large.") from None
            return public_timer(change_timer(storage_db, item, {
                "end_at": end, "duration_minutes": item["duration_minutes"] + minutes,
            }), now)

    @mcp.tool(title="Stop Pomodoro", annotations=DESTRUCTIVE)
    def stop_pomodoro() -> Pomodoro:
        """End a running or paused timer. This discards remaining time, ends auto-cycle and
        resets the current streak. The personal best is kept. Use pause_pomodoro for a temporary break."""
        with account(write=True) as (storage_db, owner_key, owner, now):
            if isinstance(owner_key, int):
                return pomodoro_jobs.stop_linked(storage_db, owner_key, owner, now)
            item = controlled(storage_db, owner, now, ("running", "paused"))
            return public_timer(change_timer(storage_db, item, {
                "state": "stopped", "end_at": None, "remaining_seconds": 0, "streak": 0,
                "auto_cycle": False,
            }), now)

    @mcp.tool(title="Restart Pomodoro", annotations=UPDATE)
    def restart_pomodoro(
        mode: PomodoroMode, duration_minutes: OptionalPositiveMinutes = None,
    ) -> Pomodoro:
        """Restart a completed personal phase as focus or break, retaining your current streak.
        Unlinked accounts require active pomodoro.completed monitoring; if missing, nothing
        changes, so tell the user notifications are not active, offer to enable pomodoro.completed
        in this chat, and retry once subscribed.
        """
        with account(write=True) as (storage_db, owner_key, owner, now):
            if isinstance(owner_key, int):
                return pomodoro_jobs.restart_linked(
                    storage_db, owner_key, owner, now,
                    mode=mode, duration_minutes=duration_minutes,
                )
            item = controlled(storage_db, owner, now, ("completed",))
            return public_timer(change_timer(storage_db, item, {
                **phase(mode, duration_minutes, now),
                "binding": bind_subscription(storage_db, owner, now),
            }), now)

    @mcp.tool(title="Configure Pomodoro Auto Cycle", annotations=UPDATE)
    def set_pomodoro_auto_cycle(
        enabled: Annotated[
            bool, Field(strict=True, description="Enable or disable automatic focus/break cycling."),
        ], focus_minutes: PositiveMinutes = 30,
        break_minutes: PositiveMinutes = 5,
    ) -> Pomodoro:
        """Configure automatic focus/break cycles without changing the current phase end.
        For unlinked timers, a long offline interval completes only the recorded phase and
        disables auto-cycle. Linked Discord timers use Discord scheduler transitions.
        """
        with account(write=True) as (storage_db, owner_key, owner, now):
            if isinstance(owner_key, int):
                return pomodoro_jobs.set_auto_cycle_linked(
                    storage_db, owner_key, owner, now,
                    enabled=enabled, focus_minutes=focus_minutes,
                    break_minutes=break_minutes,
                )
            item = controlled(storage_db, owner, now, ("running", "paused"))
            boundary = stored_time(item["end_at"]) if item["state"] == "running" else now + timedelta(seconds=item["remaining_seconds"])
            phase("focus", focus_minutes, boundary)
            phase("break", break_minutes, boundary)
            return public_timer(change_timer(storage_db, item, {
                "auto_cycle": enabled, "focus_minutes": focus_minutes, "break_minutes": break_minutes,
            }), now)
