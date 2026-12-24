import asyncio
import hashlib
import json
import secrets
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Literal

from bson import ObjectId
from cryptography.fernet import Fernet, InvalidToken
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from mcp import Method
from mcp.shared.exceptions import MCPError
from mcp.types import EmptyResult
from pydantic import BaseModel, Field, SecretStr, field_validator
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError, PyMongoError

from config.mcp_env import WebhookSettings
from mcp_tools.auth import Identity
from mcp_tools.webhook import signing_key, verify_callback
from services.todo_service import account_id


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


TODO_DUE = {
    "name": "todo.due",
    "description": "A scheduled reminder for a personal task is due. Both times are UTC.",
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


def subscription_collection(db: Database, name: str):
    collections = {
        "todo.due": "mcp_subscriptions", "reminder.due": "mcp_reminder_subscriptions",
        "pomodoro.completed": "mcp_pomodoro_subscriptions",
    }
    if name not in collections:
        raise ValueError("Unknown event name.")
    return db[collections[name]]


def _now() -> datetime:
    return datetime.now(UTC)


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


def _subscription_id(identity: Identity, params: Unsubscribe) -> str:
    fields = [identity.issuer, identity.subject, params.delivery.url, params.name, params.arguments]
    canonical = json.dumps(fields, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _delivery(record: dict, cipher: Fernet, now: datetime) -> dict:
    delivery = json.loads(cipher.decrypt(record["delivery"]))
    if "previous_secret" in delivery and record["rotate_until"].replace(tzinfo=UTC) <= now:
        del delivery["previous_secret"]
    return delivery


def active_subscription(
    db: Database, user_id: ObjectId, now: datetime, *, name: str = "todo.due"
) -> dict | None:
    # Missing or revoked access is final. Let database and key failures propagate for retry.
    record = subscription_collection(db, name).find_one({
        "_id": user_id, "expires_at": {"$gt": now}, "verified_at": {"$type": "date"},
    })
    if not record or account_id(db, record["issuer"], record["subject"], create=False) != user_id:
        return None
    if name == "todo.due":
        link = db.account_identities.find_one({"account_id": user_id, "discord_user_id": {"$exists": True}})
        if link and (link.get("discord_link_state") == "migrating" or (
            link.get("discord_link_state") == "active" and record.get("discord_user_id") != link["discord_user_id"]
        )):
            return None
    key = WebhookSettings().mcp_webhook_key
    if not key:
        raise RuntimeError("Webhook key unavailable.")
    delivery = _delivery(record, Fernet(key.get_secret_value()), now)
    return {"_id": record["subscription_id"], "generation": record["generation"], **delivery}


def active_reminder_subscription(db: Database, user_id: ObjectId, now: datetime) -> dict | None:
    return active_subscription(db, user_id, now, name="reminder.due")


def _subscribe(
    db: Database,
    identity: Identity,
    params: Subscribe,
    cipher: Fernet,
    grant_expiry: datetime | None,
) -> Subscription:
    now = _now()
    # Using the account as _id enforces one chat and allows atomic replacement after expiry.
    user_id = account_id(db, identity.issuer, identity.subject, create=False)
    binding = db.account_identities.find_one({"account_id": user_id, "discord_user_id": {"$exists": True}}) if user_id else None
    if params.name == "todo.due" and binding and binding.get("discord_link_state") in ("active", "migrating"):
        if binding.get("discord_link_state") != "active" or identity.discord_user_id != binding["discord_user_id"]:
            raise MCPError(-32602, "Reconnect with the approved Discord sharing consent before monitoring shared tasks.")
    collection = subscription_collection(db, params.name)
    old = collection.find_one({"_id": user_id}) if user_id else None
    subscription_id = _subscription_id(identity, params)
    delivery = {"url": params.delivery.url, "secret": params.delivery.secret.get_secret_value()}
    generation = None
    verified_at = rotate_until = None
    if old and old["expires_at"].replace(tzinfo=UTC) > now:
        if old["subscription_id"] != subscription_id:
            raise MCPError(-32602, "Stop monitoring in the first chat before starting another.")
        generation = old["generation"]
        previous = _delivery(old, cipher, now)
        if previous["secret"] != delivery["secret"]:
            delivery["previous_secret"] = previous["secret"]
            rotate_until = now + timedelta(minutes=5)
        else:
            delivery = previous
            rotate_until = old["rotate_until"]
            if old["verified_at"].replace(tzinfo=UTC) > now - timedelta(minutes=5):
                verified_at = old["verified_at"]

    if not verified_at:
        verify_callback({"_id": subscription_id, "url": delivery["url"], "secret": delivery["secret"]})
        verified_at = _now()
    expires = now + timedelta(milliseconds=min(params.ttl_ms or 86_400_000, 86_400_000))
    if grant_expiry is not None:
        expires = min(expires, grant_expiry)
    checked_at = _now()
    if expires <= checked_at or (generation and old["expires_at"].replace(tzinfo=UTC) <= checked_at):
        raise MCPError(-32602, "Subscription expired during verification. Please retry.")
    if user_id is None:
        user_id = account_id(db, identity.issuer, identity.subject, create=True)
    record = {
        "_id": user_id,
        "subscription_id": subscription_id,
        "generation": generation or secrets.token_hex(16),
        "issuer": identity.issuer,
        "subject": identity.subject,
        "delivery": cipher.encrypt(json.dumps(delivery).encode()),
        "rotate_until": rotate_until,
        "verified_at": verified_at,
        "expires_at": expires,
    }
    if params.name == "todo.due" and identity.discord_user_id is not None:
        record["discord_user_id"] = identity.discord_user_id
    # Match the exact snapshot so an in-flight refresh cannot undo an unsubscribe or rotation.
    if old:
        result = collection.replace_one({"_id": user_id, "delivery": old["delivery"]}, record)
        if not result.matched_count:
            raise MCPError(-32602, "Subscription changed. Check monitoring before retrying.")
    else:
        try:
            collection.insert_one(record)
        except DuplicateKeyError:
            raise MCPError(-32602, "Monitoring already started. Stop it before changing chats.") from None
    return Subscription(id=subscription_id, refreshBefore=expires, cursor=None)


def _unsubscribe(db: Database, identity: Identity, params: Unsubscribe) -> EmptyResult:
    user_id = account_id(db, identity.issuer, identity.subject, create=False)
    if user_id is not None:
        subscription_collection(db, params.name).delete_one({
            "_id": user_id, "subscription_id": _subscription_id(identity, params),
        })
    return EmptyResult()


def register_events(mcp: FastMCP, db: Database, current_identity: Callable[[], Identity]) -> None:
    key = WebhookSettings().mcp_webhook_key
    if not key:
        return
    cipher = Fernet(key.get_secret_value())
    # FastMCP's extension API nests capabilities. ChatGPT requires events at the top level.
    server = mcp._mcp_server
    get_capabilities = server.get_capabilities

    def capabilities(*args, **kwargs):
        return get_capabilities(*args, **kwargs).model_copy(update={"events": {}})

    async def handle(ctx, params: EventParams):
        try:
            identity = current_identity()
            if isinstance(params, Subscribe):
                token = get_access_token()
                expiry = None
                if token and token.expires_at is not None:
                    expiry = datetime.fromtimestamp(token.expires_at, UTC)
                return await asyncio.to_thread(_subscribe, db, identity, params, cipher, expiry)
            if isinstance(params, Unsubscribe):
                return await asyncio.to_thread(_unsubscribe, db, identity, params)
            return EventCatalog(events=[TODO_DUE, REMINDER_DUE, POMODORO_COMPLETED])
        except ToolError:
            raise MCPError(-32602, "Task read access required.") from None
        except (PyMongoError, InvalidToken):
            raise MCPError(-32603, "Subscription storage unavailable.") from None

    server.get_capabilities = capabilities
    server.add_method(Method("events/list", EventParams, EventCatalog), handle)
    server.add_method(Method("events/subscribe", Subscribe, Subscription), handle)
    server.add_method(Method("events/unsubscribe", Unsubscribe, EmptyResult), handle)
