from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any

from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError


SHARING_MODES = ("invited", "selected", "off")
ASSIGNMENT_MODES = ("members", "self")
DELIVERY_MODES = ("dm", "home")
MAX_CHANNEL_CHOICES = 100

ACTION_WORKSPACE_SETTINGS = "open_workspace_settings"
MODAL_WORKSPACE_SETTINGS = "workspace_settings_modal"
SHARING_BLOCK_ID = "workspace_sharing_block"
SHARING_ACTION_ID = "workspace_sharing"
CHANNELS_BLOCK_ID = "workspace_channels_block"
CHANNELS_ACTION_ID = "workspace_channels"
ASSIGNMENT_BLOCK_ID = "workspace_assignment_block"
ASSIGNMENT_ACTION_ID = "workspace_assignment"
DELIVERY_BLOCK_ID = "workspace_delivery_block"
DELIVERY_ACTION_ID = "workspace_delivery"
WORKSPACE_ERROR = "Workspace settings changed. Close the form and try again."
CHANNEL_CHOICE_ERROR = "Choose only channels available in this workspace."


class PolicyError(ValueError):
    pass


class PolicyRevisionError(PolicyError):
    pass


def current_utc() -> datetime:
    return datetime.now(UTC)


def _defaults() -> dict:
    return {
        "sharing_mode": "invited",
        "selected_channels": [],
        "assignment_mode": "members",
        "assignment_delivery": "dm",
        "revision": 0,
        "editor": None,
        "updated_at": None,
    }


def _clean_channels(value: object, *, limit: int = 1000) -> list[str]:
    if not isinstance(value, list) or len(value) > limit:
        raise PolicyError("Invalid channel selection.")
    channels: list[str] = []
    for channel in value:
        if not isinstance(channel, str) or not channel or len(channel) > 64:
            raise PolicyError("Invalid channel selection.")
        if channel not in channels:
            channels.append(channel)
    return channels


def _stored_policy(record: dict | None, team: str) -> dict:
    policy = _defaults()
    if not record:
        return policy
    if record.get("_id") != team:
        return policy
    sharing_mode = record.get("sharing_mode")
    policy["sharing_mode"] = sharing_mode if sharing_mode in SHARING_MODES else "off"
    assignment_mode = record.get("assignment_mode")
    policy["assignment_mode"] = (
        assignment_mode if assignment_mode in ASSIGNMENT_MODES else "self"
    )
    delivery = record.get("assignment_delivery")
    policy["assignment_delivery"] = (
        delivery if delivery in DELIVERY_MODES else "home"
    )
    try:
        policy["selected_channels"] = _clean_channels(
            record.get("selected_channels", [])
        )
    except PolicyError:
        policy["selected_channels"] = []
    revision = record.get("revision", 0)
    policy["revision"] = (
        revision if type(revision) is int and revision >= 0 else 0
    )
    policy["editor"] = record.get("editor") if isinstance(record.get("editor"), str) else None
    policy["updated_at"] = record.get("updated_at")
    return policy


def load_policy(db: Database, team: str) -> dict:
    if not isinstance(team, str) or not team.strip():
        raise PolicyError("A verified workspace ID is required.")
    if db is None:
        return _defaults()
    return _stored_policy(
        db.slack_workspace_settings.find_one({"_id": team}),
        team,
    )


def _validated_changes(changes: dict) -> tuple[dict, list[str] | None]:
    if not isinstance(changes, dict):
        raise PolicyError("Invalid workspace settings.")
    allowed = {
        "sharing_mode",
        "selected_channels",
        "assignment_mode",
        "assignment_delivery",
        "visible_channels",
    }
    if changes.keys() - allowed:
        raise PolicyError("Invalid workspace settings.")
    updates: dict[str, Any] = {}
    if "sharing_mode" in changes:
        if changes["sharing_mode"] not in SHARING_MODES:
            raise PolicyError("Invalid sharing mode.")
        updates["sharing_mode"] = changes["sharing_mode"]
    if "assignment_mode" in changes:
        if changes["assignment_mode"] not in ASSIGNMENT_MODES:
            raise PolicyError("Invalid assignment mode.")
        updates["assignment_mode"] = changes["assignment_mode"]
    if "assignment_delivery" in changes:
        if changes["assignment_delivery"] not in DELIVERY_MODES:
            raise PolicyError("Invalid assignment delivery mode.")
        updates["assignment_delivery"] = changes["assignment_delivery"]
    visible = None
    if "visible_channels" in changes:
        visible = _clean_channels(changes["visible_channels"], limit=MAX_CHANNEL_CHOICES)
    if "selected_channels" in changes:
        updates["selected_channels"] = _clean_channels(
            changes["selected_channels"]
        )
    return updates, visible


def _invalidate_assignment_jobs(db: Database, team: str, stamp: datetime) -> None:
    db.slack_jobs.update_many(
        {
            "team": team,
            "kind": "assignment",
            "$or": [
                {"status": {"$in": ["active", "paused"]}},
                {
                    "status": "leased",
                    "dispatch_state": {"$ne": "sending"},
                },
            ],
        },
        {
            "$set": {
                "status": "cancelled",
                "next_attempt_at": None,
                "claim_token": None,
                "lease_until": None,
                "dispatch_state": None,
                "last_error": "Workspace policy changed.",
                "updated_at": stamp,
            }
        },
    )


def save_policy(
    db: Database,
    team: str,
    editor: str,
    revision: int,
    changes: dict,
) -> dict:
    if not isinstance(team, str) or not team.strip():
        raise PolicyError("A verified workspace ID is required.")
    if not isinstance(editor, str) or not editor.strip():
        raise PolicyError("A verified editor ID is required.")
    if type(revision) is not int or revision < 0:
        raise PolicyError("Invalid settings revision.")
    updates, visible = _validated_changes(changes)
    stamp = current_utc()
    if "selected_channels" in updates and visible is not None:
        current = load_policy(db, team)
        requested = set(updates["selected_channels"])
        visible_set = set(visible)
        if requested - visible_set:
            raise PolicyError(CHANNEL_CHOICE_ERROR)
        preserved = set(current["selected_channels"]) - visible_set
        updates["selected_channels"] = sorted(preserved | requested)
    updates.update({"editor": editor, "updated_at": stamp})
    if revision == 0:
        record = {
            "_id": team,
            "sharing_mode": "invited",
            "selected_channels": [],
            "assignment_mode": "members",
            "assignment_delivery": "dm",
            **updates,
            "revision": 1,
        }
        try:
            db.slack_workspace_settings.insert_one(record)
        except DuplicateKeyError:
            raise PolicyRevisionError(WORKSPACE_ERROR) from None
    else:
        record = db.slack_workspace_settings.find_one_and_update(
            {"_id": team, "revision": revision},
            {"$set": updates, "$inc": {"revision": 1}},
            return_document=ReturnDocument.AFTER,
        )
        if record is None:
            raise PolicyRevisionError(WORKSPACE_ERROR)
    _invalidate_assignment_jobs(db, team, stamp)
    return _stored_policy(record, team)


def _response_data(response: object) -> dict:
    data = getattr(response, "data", response)
    return dict(data) if isinstance(data, dict) else {}


async def _call(client, method: str, timeout: float = 5.0, **kwargs):
    function = getattr(client, method, None)
    if function is None:
        return None
    try:
        return await asyncio.wait_for(function(**kwargs), timeout=timeout)
    except Exception:
        return None


async def is_workspace_admin(client, team: str, user: str) -> bool:
    if (
        not isinstance(team, str)
        or not team
        or not isinstance(user, str)
        or not user
    ):
        return False
    response = await _call(client, "users_info", user=user)
    if response is None:
        return False
    data = _response_data(response)
    profile = data.get("user")
    if data.get("ok") is not True or not isinstance(profile, dict):
        return False
    if profile.get("id") != user or profile.get("team_id") != team:
        return False
    if profile.get("deleted") is True:
        return False
    if profile.get("is_bot") is True or profile.get("is_app_user") is True:
        return False
    return any(
        profile.get(field) is True
        for field in ("is_admin", "is_owner", "is_primary_owner")
    )


def _eligible_channel_shape(team: str, channel: str, info: object) -> bool:
    if not isinstance(info, dict):
        return False
    if info.get("id") != channel:
        return False
    team_ids = [
        value
        for value in (info.get("team_id"), info.get("context_team_id"))
        if value is not None
    ]
    if not team_ids or any(value != team for value in team_ids):
        return False
    shared_teams = info.get("shared_team_ids")
    if shared_teams is not None and shared_teams != [team]:
        return False
    if any(
        info.get(flag) is True
        for flag in (
            "is_archived",
            "is_im",
            "is_mpim",
            "is_shared",
            "is_ext_shared",
            "is_pending_ext_shared",
            "is_org_shared",
            "is_federated",
            "is_external",
            "is_pending",
        )
    ):
        return False
    if info.get("pending_shared"):
        return False
    channel_type = info.get("type")
    if channel_type is not None and channel_type not in (
        "public_channel",
        "private_channel",
    ):
        return False
    if not any(
        info.get(flag) is True
        for flag in ("is_channel", "is_group", "is_private")
    ):
        return False
    return info.get("is_member") is True


async def _all_members(client, channel: str) -> list[str] | None:
    cursor: str | None = None
    seen: set[str] = set()
    members: list[str] = []
    while True:
        kwargs: dict[str, Any] = {"channel": channel, "limit": 200}
        if cursor:
            kwargs["cursor"] = cursor
        response = await _call(client, "conversations_members", **kwargs)
        if response is None:
            return None
        data = _response_data(response)
        page = data.get("members")
        if data.get("ok") is not True or not isinstance(page, list):
            return None
        for member in page:
            if isinstance(member, str) and member and member not in members:
                members.append(member)
        metadata = data.get("response_metadata")
        next_cursor = (
            metadata.get("next_cursor")
            if isinstance(metadata, dict)
            else None
        )
        if not next_cursor:
            return members
        if not isinstance(next_cursor, str) or next_cursor in seen:
            return None
        seen.add(next_cursor)
        cursor = next_cursor


async def _channel_authorized(
    client,
    team: str,
    channel: str,
    user: str,
) -> bool:
    response = await _call(client, "conversations_info", channel=channel)
    if response is None:
        return False
    data = _response_data(response)
    info = data.get("channel")
    if data.get("ok") is not True or not _eligible_channel_shape(
        team, channel, info
    ):
        return False
    members = await _all_members(client, channel)
    return members is not None and user in members


async def can_share(
    client,
    team: str,
    channel: str,
    user: str,
    policy: dict,
) -> bool:
    if (
        not isinstance(team, str)
        or not team
        or not isinstance(channel, str)
        or not channel
        or not isinstance(user, str)
        or not user
        or not isinstance(policy, dict)
    ):
        return False
    mode = policy.get("sharing_mode")
    if mode == "off":
        return False
    if mode == "selected":
        selected = policy.get("selected_channels")
        if not isinstance(selected, list) or channel not in selected:
            return False
    elif mode != "invited":
        return False
    return await _channel_authorized(client, team, channel, user)


async def _bot_user_id(client) -> str | None:
    response = await _call(client, "auth_test")
    if response is None:
        return None
    data = _response_data(response)
    user = data.get("user_id")
    return user if data.get("ok") is True and isinstance(user, str) else None


async def eligible_members(
    client,
    team: str,
    channel: str,
    user: str,
    policy: dict,
) -> list[str]:
    if not await can_share(client, team, channel, user, policy):
        return []
    members = await _all_members(client, channel)
    if members is None:
        return []
    bot = await _bot_user_id(client)
    return [member for member in members if member != bot]


async def visible_channels(
    client,
    team: str,
    user: str,
) -> list[dict]:
    cursor: str | None = None
    seen: set[str] = set()
    candidates: list[str] = []
    while True:
        kwargs: dict[str, Any] = {
            "types": "public_channel,private_channel",
            "exclude_archived": True,
            "limit": 200,
        }
        if cursor:
            kwargs["cursor"] = cursor
        response = await _call(client, "conversations_list", **kwargs)
        if response is None:
            return []
        data = _response_data(response)
        channels = data.get("channels")
        if data.get("ok") is not True or not isinstance(channels, list):
            return []
        for channel in channels:
            if not isinstance(channel, dict):
                return []
            channel_id = channel.get("id")
            if not isinstance(channel_id, str) or not _eligible_channel_shape(
                team, channel_id, channel
            ):
                continue
            if channel_id not in candidates:
                candidates.append(channel_id)
        metadata = data.get("response_metadata")
        next_cursor = (
            metadata.get("next_cursor")
            if isinstance(metadata, dict)
            else None
        )
        if not next_cursor:
            break
        if not isinstance(next_cursor, str) or next_cursor in seen:
            return []
        seen.add(next_cursor)
        cursor = next_cursor
    visible: list[dict] = []
    for channel_id in candidates:
        if len(visible) >= MAX_CHANNEL_CHOICES:
            break
        if not await _channel_authorized(client, team, channel_id, user):
            continue
        response = await _call(
            client, "conversations_info", channel=channel_id
        )
        data = _response_data(response) if response is not None else {}
        info = data.get("channel") if isinstance(data.get("channel"), dict) else {}
        visible.append(
            {
                "id": channel_id,
                "name": str(info.get("name") or channel_id),
                "is_private": info.get("is_private") is True,
            }
        )
    visible.sort(key=lambda item: (item["name"].lower(), item["id"]))
    return visible


def _action_value(payload: dict) -> str:
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def _option(label: str, value: str) -> dict:
    return {"text": {"type": "plain_text", "text": label}, "value": value}


def workspace_settings_modal_view(
    team: str,
    user: str,
    policy: dict,
    channels: list[dict],
) -> dict:
    visible = [
        {
            "id": channel["id"],
            "name": str(channel.get("name") or channel["id"]),
        }
        for channel in channels[:MAX_CHANNEL_CHOICES]
        if isinstance(channel.get("id"), str)
    ]
    options = [
        _option(channel["name"][:75], channel["id"])
        for channel in visible
    ]
    selected_ids = set(policy.get("selected_channels") or [])
    selected_options = [
        option for option in options if option["value"] in selected_ids
    ]
    sharing_selected = policy.get("sharing_mode", "invited")
    assignment_selected = policy.get("assignment_mode", "members")
    delivery_selected = policy.get("assignment_delivery", "dm")
    sharing_options = [
        _option("Invited internal channels", "invited"),
        _option("Selected channels only", "selected"),
        _option("Off", "off"),
    ]
    assignment_options = [
        _option("Eligible channel members", "members"),
        _option("Self-assignment only", "self"),
    ]
    delivery_options = [
        _option("One private DM", "dm"),
        _option("App Home only", "home"),
    ]
    channel_element: dict[str, Any] = {
        "type": "multi_static_select",
        "action_id": CHANNELS_ACTION_ID,
        "placeholder": {"type": "plain_text", "text": "Choose channels"},
        "options": options,
    }
    if selected_options:
        channel_element["initial_options"] = selected_options
    if not options:
        channel_element["placeholder"] = {
            "type": "plain_text",
            "text": "No eligible channels available",
        }
    return {
        "type": "modal",
        "callback_id": MODAL_WORKSPACE_SETTINGS,
        "private_metadata": _action_value(
            {
                "team": team,
                "user": user,
                "revision": int(policy.get("revision") or 0),
                "visible": [channel["id"] for channel in visible],
            }
        ),
        "title": {"type": "plain_text", "text": "Workspace settings"},
        "submit": {"type": "plain_text", "text": "Save"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        "These settings control shared work in this workspace. "
                        "Narrowing access preserves records and prior Slack posts. "
                        "It also cancels pending assignment DMs. Personal tasks, "
                        "reminders, habits and timers are unchanged."
                    ),
                },
            },
            {
                "type": "input",
                "block_id": SHARING_BLOCK_ID,
                "label": {"type": "plain_text", "text": "Shared lists"},
                "element": {
                    "type": "static_select",
                    "action_id": SHARING_ACTION_ID,
                    "options": sharing_options,
                    "initial_option": next(
                        option
                        for option in sharing_options
                        if option["value"] == sharing_selected
                    ),
                },
            },
            {
                "type": "input",
                "block_id": CHANNELS_BLOCK_ID,
                "optional": True,
                "label": {"type": "plain_text", "text": "Selected channels"},
                "hint": {
                    "type": "plain_text",
                    "text": (
                        "Used only for Selected channels only. Channels you cannot "
                        "see keep their existing state."
                    ),
                },
                "element": channel_element,
            },
            {
                "type": "input",
                "block_id": ASSIGNMENT_BLOCK_ID,
                "label": {"type": "plain_text", "text": "Who can assign"},
                "element": {
                    "type": "static_select",
                    "action_id": ASSIGNMENT_ACTION_ID,
                    "options": assignment_options,
                    "initial_option": next(
                        option
                        for option in assignment_options
                        if option["value"] == assignment_selected
                    ),
                },
            },
            {
                "type": "input",
                "block_id": DELIVERY_BLOCK_ID,
                "label": {"type": "plain_text", "text": "New assignments"},
                "element": {
                    "type": "static_select",
                    "action_id": DELIVERY_ACTION_ID,
                    "options": delivery_options,
                    "initial_option": next(
                        option
                        for option in delivery_options
                        if option["value"] == delivery_selected
                    ),
                },
            },
        ],
    }


def parse_workspace_modal_metadata(raw: object) -> dict | None:
    if not isinstance(raw, str) or not raw or len(raw) > 3000:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    team = payload.get("team")
    user = payload.get("user")
    revision = payload.get("revision")
    visible = payload.get("visible")
    if (
        not isinstance(team, str)
        or not team
        or not isinstance(user, str)
        or not user
        or type(revision) is not int
        or revision < 0
        or not isinstance(visible, list)
        or len(visible) > MAX_CHANNEL_CHOICES
        or any(not isinstance(channel, str) or not channel for channel in visible)
    ):
        return None
    return {
        "team": team,
        "user": user,
        "revision": revision,
        "visible": _clean_channels(visible, limit=MAX_CHANNEL_CHOICES),
    }


def _submitted_element(view: object, block_id: str, action_id: str) -> dict:
    if not isinstance(view, dict):
        return {}
    try:
        element = view["state"]["values"][block_id][action_id]
    except (KeyError, TypeError):
        return {}
    return element if isinstance(element, dict) else {}


def submitted_workspace_settings(view: object) -> dict:
    sharing = _submitted_element(
        view, SHARING_BLOCK_ID, SHARING_ACTION_ID
    ).get("selected_option")
    channels = _submitted_element(
        view, CHANNELS_BLOCK_ID, CHANNELS_ACTION_ID
    ).get("selected_options")
    assignment = _submitted_element(
        view, ASSIGNMENT_BLOCK_ID, ASSIGNMENT_ACTION_ID
    ).get("selected_option")
    delivery = _submitted_element(
        view, DELIVERY_BLOCK_ID, DELIVERY_ACTION_ID
    ).get("selected_option")
    selected_channels = []
    if isinstance(channels, list):
        for option in channels:
            if isinstance(option, dict) and isinstance(option.get("value"), str):
                selected_channels.append(option["value"])
    return {
        "sharing_mode": (
            sharing.get("value")
            if isinstance(sharing, dict) and isinstance(sharing.get("value"), str)
            else ""
        ),
        "selected_channels": selected_channels,
        "assignment_mode": (
            assignment.get("value")
            if isinstance(assignment, dict)
            and isinstance(assignment.get("value"), str)
            else ""
        ),
        "assignment_delivery": (
            delivery.get("value")
            if isinstance(delivery, dict)
            and isinstance(delivery.get("value"), str)
            else ""
        ),
    }
