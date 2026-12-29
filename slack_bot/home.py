from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.database import Database

from schemas.settings import SettingsUpdate
from services.timezone_settings import normalize_timezone, resolve_timezone
from slack_bot.identity import owner
from slack_bot.todos import (
    SOURCE_HOME,
    VIEW_ALL,
    VIEW_COMPLETED,
    VIEW_TODAY,
    TimezoneRequiredError,
    normalize_view_filter,
    todo_blocks,
    view_page,
)

MAX_HOME_BLOCKS = 100
MODAL_SETTINGS = "settings_modal"
SETTINGS_TIMEZONE_BLOCK_ID = "timezone_block"
SETTINGS_TIMEZONE_ACTION_ID = "timezone"
SETTINGS_TIMEZONE_ERROR = (
    "Use a valid IANA timezone, such as Europe/Ljubljana."
)


def saved_timezone(db: Database, account: ObjectId | None) -> str | None:
    if db is None or not isinstance(account, ObjectId):
        return None
    record = db.user_settings.find_one({"account_id": account}, {"timezone": 1})
    raw = record.get("timezone") if record else None
    return normalize_timezone(raw) if isinstance(raw, str) else None


def save_timezone(
    db: Database,
    account: ObjectId,
    raw: str,
) -> str:
    resolved = resolve_timezone(raw if isinstance(raw, str) else "")
    if resolved is None:
        raise ValueError(SETTINGS_TIMEZONE_ERROR)
    now = datetime.now(UTC).isoformat()
    fields = SettingsUpdate(
        account_id=account,
        timezone=resolved,
        updated_at=now,
    ).model_dump(exclude_none=True)
    db.user_settings.find_one_and_update(
        {"account_id": account},
        {"$set": fields, "$setOnInsert": {"created_at": now}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return resolved


def settings_modal_view(
    team: str,
    user: str,
    timezone: str | None = None,
) -> dict:
    element = {
        "type": "plain_text_input",
        "action_id": SETTINGS_TIMEZONE_ACTION_ID,
        "min_length": 1,
        "max_length": 100,
        "placeholder": {"type": "plain_text", "text": "Europe/Ljubljana"},
    }
    if timezone:
        element["initial_value"] = timezone
    return {
        "type": "modal",
        "callback_id": MODAL_SETTINGS,
        "private_metadata": json.dumps(
            {"team": team, "user": user},
            separators=(",", ":"),
        ),
        "title": {"type": "plain_text", "text": "My settings"},
        "submit": {"type": "plain_text", "text": "Save"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "input",
                "block_id": SETTINGS_TIMEZONE_BLOCK_ID,
                "label": {"type": "plain_text", "text": "Timezone"},
                "hint": {
                    "type": "plain_text",
                    "text": "IANA timezone or common alias, such as Europe/Ljubljana.",
                },
                "element": element,
            }
        ],
    }


def parse_settings_modal_metadata(raw: object) -> tuple[str, str] | None:
    if not isinstance(raw, str) or not raw or len(raw) > 2000:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    team = payload.get("team")
    user = payload.get("user")
    if (
        not isinstance(team, str)
        or not team
        or not isinstance(user, str)
        or not user
    ):
        return None
    return team, user


def submitted_timezone(view: object) -> str:
    if not isinstance(view, dict):
        return ""
    try:
        value = view["state"]["values"][SETTINGS_TIMEZONE_BLOCK_ID][
            SETTINGS_TIMEZONE_ACTION_ID
        ]["value"]
    except (KeyError, TypeError):
        return ""
    return value if isinstance(value, str) else ""


async def publish_home(
    client,
    db: Database,
    team: str,
    user: str,
    page: int = 0,
    view_filter: str = VIEW_ALL,
) -> None:
    selected = normalize_view_filter(view_filter)
    owner_id = await owner(db, team, user, create=False)
    timezone_missing = False
    if owner_id is None:
        rows, current_page, has_more = [], 0, False
        timezone_missing = selected in (VIEW_TODAY, VIEW_COMPLETED)
    else:
        zone = None
        if selected in (VIEW_TODAY, VIEW_COMPLETED):
            zone = await asyncio.to_thread(saved_timezone, db, owner_id)
            if zone is None:
                timezone_missing = True
        if timezone_missing:
            rows, current_page, has_more = [], 0, False
        else:
            try:
                rows, current_page, has_more = await asyncio.to_thread(
                    view_page,
                    db,
                    owner_id,
                    selected,
                    page,
                    timezone=zone,
                )
            except TimezoneRequiredError:
                rows, current_page, has_more = [], 0, False
                timezone_missing = True
    # Slack allows at most 100 Home blocks; each page is bounded well below that.
    blocks = todo_blocks(
        rows,
        source=SOURCE_HOME,
        page=current_page,
        has_more=has_more,
        view_filter=selected,
        timezone_missing=timezone_missing,
    )[:MAX_HOME_BLOCKS]
    await client.views_publish(
        user_id=user,
        view={"type": "home", "blocks": blocks},
    )
