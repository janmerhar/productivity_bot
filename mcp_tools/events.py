import asyncio
import hashlib
import json
import secrets
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from bson import ObjectId
from cryptography.fernet import Fernet, InvalidToken
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from mcp import Method
from mcp.shared.exceptions import MCPError
from mcp.types import EmptyResult
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError, PyMongoError

from config.mcp_env import WebhookSettings
from mcp_tools.auth import Identity
from mcp_tools.event_catalog import (
    POMODORO_COMPLETED,
    REMINDER_DUE,
    TODO_DUE,
    Callback,
    EventCatalog,
    EventParams,
    SignedCallback,
    Subscribe,
    Subscription,
    Unsubscribe,
    _EVENT_COLLECTIONS,
    pomodoro_completed_event,
    reminder_due_event,
    subscription_collection,
    todo_due_event,
)
from mcp_tools.time_utils import utc_now as _now
from mcp_tools.webhook import verify_callback
from services.todo_service import account_id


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


def _require_todo_link(db: Database, identity: Identity, user_id: ObjectId | None) -> None:
    binding = (
        db.account_identities.find_one({"account_id": user_id, "discord_user_id": {"$exists": True}})
        if user_id else None
    )
    if binding and binding.get("discord_link_state") in ("active", "migrating"):
        if binding.get("discord_link_state") != "active" or identity.discord_user_id != binding["discord_user_id"]:
            raise MCPError(-32602, "Reconnect with the approved Discord sharing consent before monitoring shared tasks.")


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
    if params.name == "todo.due":
        _require_todo_link(db, identity, user_id)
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


def register_events(
    mcp: FastMCP, db: Database, current_identity: Callable[[], Identity],
    *, webhook_key: SecretStr | None = None,
) -> None:
    key = webhook_key if webhook_key is not None else WebhookSettings().mcp_webhook_key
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
