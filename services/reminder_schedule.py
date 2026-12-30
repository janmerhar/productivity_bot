from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from croniter import croniter
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from schemas.reminders import ReminderSchedule


class ReminderScheduleError(ValueError):
    """A schedule cannot be parsed or has no valid occurrence."""


def parse_reminder_time(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is not None:
            utc = parsed.astimezone(UTC)
            # Compare at MongoDB's millisecond precision, including on retries.
            return utc.replace(microsecond=utc.microsecond // 1000 * 1000)
    except (TypeError, ValueError, OverflowError):
        pass
    raise ReminderScheduleError("Use an ISO 8601 date and time with a UTC offset or Z.")


def stored_utc(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _validated_schedule(
    schedule: Mapping[str, Any] | ReminderSchedule,
) -> ReminderSchedule:
    try:
        parsed = (
            schedule
            if isinstance(schedule, ReminderSchedule)
            else ReminderSchedule.from_document(schedule)
        )
    except ValueError as exc:
        raise ReminderScheduleError(str(exc)) from None
    if parsed.remind_at is not None:
        parse_reminder_time(parsed.remind_at)
    else:
        cron = " ".join((parsed.cron or "").split())
        if len(cron.split()) != 5 or not croniter.is_valid(cron):
            raise ReminderScheduleError(
                "Provide a five-field cron expression and IANA timezone."
            )
        try:
            ZoneInfo(parsed.timezone or "")
        except (ValueError, ZoneInfoNotFoundError):
            raise ReminderScheduleError("Use a valid IANA timezone.") from None
    if parsed.expires_at is not None:
        parse_reminder_time(parsed.expires_at)
    return parsed


def next_occurrence(
    schedule: Mapping[str, Any] | ReminderSchedule,
    after: datetime,
) -> datetime | None:
    parsed = _validated_schedule(schedule)
    if after.tzinfo is None:
        after = after.replace(tzinfo=UTC)
    else:
        after = after.astimezone(UTC)
    if parsed.remind_at:
        candidate = parse_reminder_time(parsed.remind_at)
        if candidate <= after:
            return None
    else:
        zone = ZoneInfo(parsed.timezone or "")
        # Iterate naive wall times so DST gaps and folds are resolved explicitly.
        iterator = croniter(
            canonical_cron(parsed.cron),
            after.astimezone(zone).replace(tzinfo=None),
            max_years_between_matches=8,
        )
        try:
            while True:
                wall = iterator.get_next(datetime)
                candidate = wall.replace(tzinfo=zone, fold=0).astimezone(UTC)
                if (
                    candidate > after
                    and candidate.astimezone(zone).replace(tzinfo=None) == wall
                ):
                    break
        except ValueError:
            raise ReminderScheduleError(
                "No matching cron occurrence within eight years."
            ) from None
    expiry = parse_reminder_time(parsed.expires_at) if parsed.expires_at else None
    return None if expiry and candidate >= expiry else candidate


def canonical_cron(value: str | None) -> str:
    return " ".join((value or "").split())
