from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from croniter import croniter
from fastmcp.exceptions import ToolError
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mcp_tools.time_utils import parse_time, stored_time
from schemas.reminders import (
    Reminder,
    ReminderSchedule,
    StandaloneReminderDelivery,
)


def occurrence(subscription: dict, when: datetime) -> dict:
    return StandaloneReminderDelivery(
        event_id=uuid4().hex,
        subscription_id=subscription["_id"],
        generation=subscription["generation"],
        next_attempt_at=when,
    ).to_document()


def schedule_values(remind_at, cron, timezone, expires_at) -> dict:
    expiry = parse_time(expires_at).isoformat() if expires_at else None
    if remind_at is not None:
        if cron is not None or timezone is not None:
            raise ToolError("Choose remind_at or cron with timezone.")
        schedule = ReminderSchedule(
            remind_at=parse_time(remind_at).isoformat(),
            expires_at=expiry,
        )
    else:
        if not cron or not timezone or len(cron.split()) != 5 or not croniter.is_valid(cron):
            raise ToolError("Provide a five-field cron expression and IANA timezone.")
        try:
            ZoneInfo(timezone)
        except (ValueError, ZoneInfoNotFoundError):
            raise ToolError("Use a valid IANA timezone.") from None
        schedule = ReminderSchedule(
            cron=" ".join(cron.split()),
            timezone=timezone,
            expires_at=expiry,
        )
    return schedule.to_document()


def next_occurrence(
    schedule: Mapping[str, Any] | ReminderSchedule,
    after: datetime,
) -> datetime | None:
    parsed = (
        schedule
        if isinstance(schedule, ReminderSchedule)
        else ReminderSchedule.from_document(schedule)
    )
    if parsed.remind_at:
        candidate = parse_time(parsed.remind_at)
        if candidate <= after:
            return None
    else:
        zone = ZoneInfo(parsed.timezone)
        # Iterate naive wall times so DST gaps and folds are resolved explicitly.
        iterator = croniter(parsed.cron, after.astimezone(zone).replace(tzinfo=None),
                            max_years_between_matches=8)
        try:
            while True:
                wall = iterator.get_next(datetime)
                candidate = wall.replace(tzinfo=zone, fold=0).astimezone(UTC)
                if candidate > after and candidate.astimezone(zone).replace(tzinfo=None) == wall:
                    break
        except ValueError:
            raise ToolError("No matching cron occurrence within eight years.") from None
    expiry = parsed.expires_at
    return None if expiry and candidate >= parse_time(expiry) else candidate


def public_reminder(item: dict) -> Reminder:
    when = stored_time(item.get("next_occurrence"))
    schedule = ReminderSchedule.from_document(item["schedule"])
    return Reminder(
        id=str(item["_id"]),
        revision=item["revision"],
        title=item["title"],
        description=item.get("description"),
        status=item["status"],
        next_occurrence=when.isoformat() if when else None,
        remind_at=schedule.remind_at,
        cron=schedule.cron,
        timezone=schedule.timezone,
        expires_at=schedule.expires_at,
        paused_until=stored_time(item["paused_until"]).isoformat() if item.get("paused_until") else None,
    )


def merged_schedule(
    old: Mapping[str, Any], remind_at: str | None, cron: str | None,
    timezone: str | None, expires_at: str | None,
) -> dict:
    if all(value is None for value in (remind_at, cron, timezone, expires_at)):
        return old
    return schedule_values(
        remind_at if remind_at is not None else (old.get("remind_at") if cron is None and timezone is None else None),
        cron if cron is not None else (old.get("cron") if remind_at is None else None),
        timezone if timezone is not None else (old.get("timezone") if remind_at is None else None),
        expires_at if expires_at is not None else old.get("expires_at"),
    )
