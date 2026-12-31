from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field, SecretStr, field_validator
from pymongo.database import Database

from mcp_tools.webhook import signing_key


class EventParams(BaseModel, extra="forbid"):
    meta: dict | None = Field(default=None, alias="_meta")


class EventCatalog(BaseModel):
    events: list[dict]


class Callback(BaseModel, extra="forbid"):
    mode: Literal["webhook"]
    url: str = Field(min_length=1, max_length=8192, repr=False)


class SignedCallback(Callback):
    secret: SecretStr

    @field_validator("secret")
    @classmethod
    def valid_secret(cls, value: SecretStr) -> SecretStr:
        signing_key(value.get_secret_value())
        return value


class Unsubscribe(EventParams):
    name: Literal["todo.due", "reminder.due", "pomodoro.completed"]
    arguments: dict = Field(default_factory=dict, max_length=0)
    delivery: Callback


class Subscribe(Unsubscribe):
    delivery: SignedCallback
    cursor: None = None
    ttl_ms: int | None = Field(default=None, alias="ttlMs", strict=True, gt=0)


class Subscription(BaseModel):
    id: str
    refresh_before: datetime = Field(alias="refreshBefore")
    cursor: None
    truncated: bool = False


TODO_MONITOR_REQUEST = "Monitor my todo reminders in this chat and include suggested replies with each one."

TODO_DUE = {
    "name": "todo.due",
    "description": (
        "A personal task reminder is due. Both times are UTC. The todo_id identifies the task "
        "for follow-up requests to change its status, edit, duplicate or delete it."
    ),
    "delivery": ["webhook"],
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    "payloadSchema": {
        "type": "object",
        "properties": {
            "todo_id": {"type": "string"},
            "title": {"type": "string"},
            "due_at": {"type": "string", "format": "date-time"},
            "remind_at": {"type": "string", "format": "date-time"},
        },
        "required": ["todo_id", "title", "due_at", "remind_at"],
        "additionalProperties": False,
    },
}

REMINDER_DUE = {
    "name": "reminder.due",
    "description": "A scheduled personal standalone reminder is due.",
    "delivery": ["webhook"],
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    "payloadSchema": {
        "type": "object",
        "properties": {
            "reminder_id": {"type": "string"}, "title": {"type": "string"},
            "scheduled_at": {"type": "string", "format": "date-time"},
        },
        "required": ["reminder_id", "title", "scheduled_at"],
        "additionalProperties": False,
    },
}


POMODORO_COMPLETED = {
    "name": "pomodoro.completed",
    "description": "A personal focus or break phase has completed at its scheduled UTC end.",
    "delivery": ["webhook"],
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    "payloadSchema": {
        "type": "object",
        "properties": {
            "session_id": {"type": "string"}, "mode": {"type": "string", "enum": ["focus", "break"]},
            "completed_at": {"type": "string", "format": "date-time"},
        },
        "required": ["session_id", "mode", "completed_at"], "additionalProperties": False,
    },
}

_EVENT_COLLECTIONS = {
    "todo.due": "mcp_subscriptions",
    "reminder.due": "mcp_reminder_subscriptions",
    "pomodoro.completed": "mcp_pomodoro_subscriptions",
}


def subscription_collection(db: Database, name: str):
    try:
        return db[_EVENT_COLLECTIONS[name]]
    except KeyError:
        raise ValueError("Unknown event name.") from None


def todo_due_event(item: dict, due_at: datetime, remind_at: datetime) -> dict:
    return {
        "eventId": item["reminder"]["event_id"],
        "name": TODO_DUE["name"],
        "timestamp": remind_at.isoformat(),
        "cursor": None,
        "data": {
            "todo_id": str(item["_id"]),
            "title": item["title"],
            "due_at": due_at.isoformat(),
            "remind_at": remind_at.isoformat(),
        },
    }


def reminder_due_event(item: dict) -> dict:
    when = item["next_occurrence"].replace(tzinfo=UTC).isoformat()
    return {
        "eventId": item["delivery"]["event_id"], "name": REMINDER_DUE["name"],
        "timestamp": when, "cursor": None,
        "data": {"reminder_id": str(item["_id"]), "title": item["title"], "scheduled_at": when},
    }


def pomodoro_completed_event(notification: dict) -> dict:
    when = notification["completed_at"].replace(tzinfo=UTC).isoformat()
    return {
        "eventId": notification["event_id"], "name": POMODORO_COMPLETED["name"],
        "timestamp": when, "cursor": None,
        "data": {"session_id": notification["session_id"], "mode": notification["mode"],
                 "completed_at": when},
    }
