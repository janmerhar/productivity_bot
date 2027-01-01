from __future__ import annotations

import json
from datetime import date

from bson import ObjectId

ACTION_OPEN_NOTIFICATION = "open_slack_notification"
ACTION_HABIT_DM_COMPLETE = "complete_slack_habit_notification"
ACTION_HABIT_DM_SKIP = "skip_slack_habit_notification"
NOTIFICATION_KINDS = ("todo", "reminder", "habit", "timer", "shared")
OBJECT_ID_KINDS = ("todo", "reminder", "habit", "shared")
MAX_NOTIFICATION_ACTION_LENGTH = 1000
MAX_IDENTIFIER_LENGTH = 200

_REQUIRED_KEYS = frozenset({"kind", "team", "user", "source_id"})
_ALLOWED_KEYS = _REQUIRED_KEYS | {"occurrence", "revision"}


def _valid_identifier(value: object) -> str | None:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > MAX_IDENTIFIER_LENGTH
        or value != value.strip()
        or any(character.isspace() for character in value)
    ):
        return None
    return value


def _valid_occurrence_date(value: object) -> str | None:
    if (
        not isinstance(value, str)
        or len(value) != 10
        or value[4] != "-"
        or value[7] != "-"
    ):
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return value if parsed.isoformat() == value else None


def _normalize_notification_action(payload: object) -> dict | None:
    if not isinstance(payload, dict):
        return None
    if not set(payload).issubset(_ALLOWED_KEYS):
        return None
    kind = payload.get("kind")
    if not isinstance(kind, str) or kind not in NOTIFICATION_KINDS:
        return None
    team = _valid_identifier(payload.get("team"))
    user = _valid_identifier(payload.get("user"))
    source_id = _valid_identifier(payload.get("source_id"))
    if team is None or user is None or source_id is None:
        return None
    if kind in OBJECT_ID_KINDS and not ObjectId.is_valid(source_id):
        return None

    occurrence = payload.get("occurrence")
    if kind == "habit":
        occurrence = _valid_occurrence_date(occurrence)
        if occurrence is None:
            return None
    elif kind == "timer":
        occurrence = _valid_identifier(occurrence)
        if occurrence is None:
            return None
    elif occurrence is not None:
        return None

    revision = payload.get("revision")
    if revision is not None and (
        type(revision) is not int or revision < 0
    ):
        return None

    normalized = {
        "kind": kind,
        "team": team,
        "user": user,
        "source_id": source_id,
    }
    if occurrence is not None:
        normalized["occurrence"] = occurrence
    if revision is not None:
        normalized["revision"] = revision
    return normalized


def notification_action_value(
    kind: str,
    team: str,
    user: str,
    source_id: str,
    *,
    occurrence: str | None = None,
    revision: int | None = None,
) -> str:
    payload: dict = {
        "kind": kind,
        "team": team,
        "user": user,
        "source_id": source_id,
    }
    if occurrence is not None:
        payload["occurrence"] = occurrence
    if revision is not None:
        payload["revision"] = revision
    if _normalize_notification_action(payload) is None:
        raise ValueError("Invalid notification action payload.")
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    if len(encoded) > MAX_NOTIFICATION_ACTION_LENGTH:
        raise ValueError("Notification action payload is too large.")
    return encoded


def parse_notification_action(raw: object) -> dict | None:
    if (
        not isinstance(raw, str)
        or not raw
        or len(raw) > MAX_NOTIFICATION_ACTION_LENGTH
    ):
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return _normalize_notification_action(payload)
