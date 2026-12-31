from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from services.timezone_settings import normalize_timezone


def validate_due_date(value: object) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 10
        or value[4] != "-"
        or value[7] != "-"
    ):
        raise ValueError("Use a valid date in YYYY-MM-DD format.")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ValueError("Use a valid date in YYYY-MM-DD format.") from None
    if parsed.isoformat() != value:
        raise ValueError("Use a valid date in YYYY-MM-DD format.")
    return value


def _blank_or_text(value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("Provide the due date and time as text.")
    return value.strip()


def parse_deadline(date_text: str, time_text: str, timezone: str | None) -> dict:
    date_value = _blank_or_text(date_text)
    time_value = _blank_or_text(time_text)
    if not date_value and not time_value:
        return {"due_at": None, "due_date": None}
    if not date_value:
        raise ValueError("Choose a due date for the due time.")
    due_date = validate_due_date(date_value)
    if not time_value:
        return {"due_at": None, "due_date": due_date}
    if len(time_value) != 5 or time_value[2] != ":":
        raise ValueError("Use a valid time in HH:MM format.")
    try:
        parsed_time = datetime.strptime(time_value, "%H:%M").time()
    except ValueError:
        raise ValueError("Use a valid time in HH:MM format.") from None
    if parsed_time.strftime("%H:%M") != time_value:
        raise ValueError("Use a valid time in HH:MM format.")
    zone_name = normalize_timezone(timezone) if isinstance(timezone, str) else None
    if zone_name is None:
        raise ValueError("Choose a valid timezone for the due time.")
    zone = ZoneInfo(zone_name)
    parsed_date = date.fromisoformat(due_date)
    utc_due = datetime.combine(parsed_date, parsed_time, tzinfo=zone).astimezone(UTC)
    roundtrip = utc_due.astimezone(zone)
    if (
        roundtrip.date() != parsed_date
        or roundtrip.hour != parsed_time.hour
        or roundtrip.minute != parsed_time.minute
    ):
        raise ValueError("That local time does not exist in your timezone.")
    return {"due_at": utc_due, "due_date": None}


def deadline_filter(period: str, timezone: str, now: datetime) -> dict:
    if period not in {"today", "overdue", "today_or_overdue"}:
        raise ValueError("Invalid due filter.")
    zone_name = normalize_timezone(timezone) if isinstance(timezone, str) else None
    if zone_name is None:
        raise ValueError("Choose a valid timezone for the due filter.")
    if not isinstance(now, datetime):
        raise ValueError("Provide a valid current time for the due filter.")
    when_utc = now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)
    zone = ZoneInfo(zone_name)
    local_today = when_utc.astimezone(zone).date()
    today_iso = local_today.isoformat()
    start_utc = datetime.combine(local_today, time.min, tzinfo=zone).astimezone(UTC)
    tomorrow_utc = datetime.combine(
        local_today + timedelta(days=1), time.min, tzinfo=zone
    ).astimezone(UTC)
    if period == "today":
        return {"$or": [
            {"due_at": {"$gte": start_utc, "$lt": tomorrow_utc, "$not": {"$type": "array"}}},
            {"due_date": {"$eq": today_iso, "$not": {"$type": "array"}}},
        ]}
    if period == "overdue":
        return {"$or": [
            {"due_at": {"$lt": when_utc, "$not": {"$type": "array"}}},
            {"due_date": {"$lt": today_iso, "$not": {"$type": "array"}}},
        ]}
    return {"$or": [
        {"due_at": {"$lt": tomorrow_utc, "$not": {"$type": "array"}}},
        {"due_date": {"$lte": today_iso, "$not": {"$type": "array"}}},
    ]}
