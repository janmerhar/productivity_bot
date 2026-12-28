from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Annotated

from bson import ObjectId
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field
from pymongo import ReturnDocument
from pymongo.database import Database

from mcp_tools.account import todo_account
from mcp_tools.auth import Identity
from mcp_tools.common import READ, UPDATE
from schemas.settings import Settings, SettingsUpdate
from services.timezone_settings import normalize_timezone, resolve_timezone


Timezone = Annotated[
    str,
    Field(
        min_length=1,
        max_length=100,
        description="IANA timezone name, including common aliases and UTC/GMT offsets.",
    ),
]


def _owner_query(owner_key: int | ObjectId, account: ObjectId) -> dict:
    if isinstance(owner_key, int):
        return {"user_id": owner_key}
    return {"account_id": account}


def _public_settings(record: dict | None) -> Settings:
    raw = record.get("timezone") if record else None
    timezone = normalize_timezone(raw) if isinstance(raw, str) else None
    return Settings(timezone=timezone)


def saved_timezone(db: Database, owner: int | ObjectId | None, account: ObjectId | None) -> str | None:
    if owner is None:
        return None
    return _public_settings(db.user_settings.find_one(_owner_query(owner, account), {"timezone": 1})).timezone


def _save_timezone(
    settings_db: Database,
    owner_key: int | ObjectId,
    account: ObjectId,
    timezone: str,
) -> dict:
    now = datetime.now(UTC).isoformat()
    fields = SettingsUpdate(
        account_id=account,
        user_id=owner_key if isinstance(owner_key, int) else None,
        timezone=timezone,
        updated_at=now,
    ).model_dump(exclude_none=True)
    return settings_db.user_settings.find_one_and_update(
        _owner_query(owner_key, account),
        {"$set": fields, "$setOnInsert": {"created_at": now}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )


def register_settings_tools(
    mcp: FastMCP,
    db: Database,
    current_identity: Callable[[], Identity],
    *,
    discord_db: Database | None = None,
) -> None:
    @contextmanager
    def account(*, write: bool = False, create: bool = False):
        with todo_account(
            current_identity,
            db,
            discord_db,
            write=write,
            create=create,
            unavailable="Settings database unavailable.",
        ) as resolved:
            yield resolved

    @mcp.tool(title="Get Settings", annotations=READ)
    def get_settings() -> Settings:
        """Get your personal settings, including the saved IANA timezone."""
        with account() as (settings_db, owner_key, account_id):
            return Settings(timezone=saved_timezone(settings_db, owner_key, account_id))

    @mcp.tool(title="Set Timezone", annotations=UPDATE)
    def set_timezone(timezone: Timezone) -> Settings:
        """Save your personal IANA timezone for scheduling and reminders. Common aliases
        and UTC/GMT offsets are resolved. Use a valid IANA name such as Europe/Ljubljana.
        """
        resolved = resolve_timezone(timezone)
        if resolved is None:
            raise ToolError("Use a valid IANA timezone, such as Europe/Ljubljana.")
        with account(write=True, create=True) as (settings_db, owner_key, account_id):
            record = _save_timezone(settings_db, owner_key, account_id, resolved)
            return _public_settings(record)
