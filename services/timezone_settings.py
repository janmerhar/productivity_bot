import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


_TIMEZONE_ALIASES = {
    "pst": "America/Los_Angeles",
    "pdt": "America/Los_Angeles",
    "pacific": "America/Los_Angeles",
    "pt": "America/Los_Angeles",
    "mst": "America/Denver",
    "mdt": "America/Denver",
    "mountain": "America/Denver",
    "mt": "America/Denver",
    "cst": "America/Chicago",
    "cdt": "America/Chicago",
    "central": "America/Chicago",
    "ct": "America/Chicago",
    "est": "America/New_York",
    "edt": "America/New_York",
    "eastern": "America/New_York",
    "et": "America/New_York",
    "berlin": "Europe/Berlin",
    "ljubljana": "Europe/Ljubljana",
    "london": "Europe/London",
    "paris": "Europe/Paris",
    "tokyo": "Asia/Tokyo",
    "sydney": "Australia/Sydney",
}


def normalize_timezone(raw: str) -> str | None:
    candidate = raw.strip()
    if not candidate:
        return None
    if candidate.upper() in {"UTC", "GMT"}:
        return "Etc/UTC"
    try:
        ZoneInfo(candidate)
    except (ValueError, ZoneInfoNotFoundError):
        return None
    return candidate


def resolve_timezone(raw: str) -> str | None:
    text = raw.strip()
    if not text:
        return None

    validated = normalize_timezone(text)
    if validated:
        return validated

    alias = _TIMEZONE_ALIASES.get(text.lower())
    if alias:
        return alias

    offset_match = re.match(
        r"^(?:utc|gmt)\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?$",
        text.lower(),
    )
    if offset_match:
        sign, hours_text, minutes_text = offset_match.groups()
        hours = int(hours_text)
        minutes = int(minutes_text or "0")
        if 0 <= hours <= 14 and minutes == 0:
            # Etc/GMT uses an inverted sign: UTC+2 => Etc/GMT-2
            etc_sign = "-" if sign == "+" else "+"
            return f"Etc/GMT{etc_sign}{hours}"
    return None
