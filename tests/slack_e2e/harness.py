from __future__ import annotations

import asyncio
import copy
import json
import os
from dataclasses import dataclass
from urllib.parse import parse_qs
from uuid import uuid4

from aiohttp import web
from pymongo import MongoClient
from slack_bolt.request.async_request import AsyncBoltRequest
from slack_bolt.response import BoltResponse
from slack_sdk.web.async_client import AsyncWebClient

from config.slack_env import SlackSettings
from services.todo_service import ensure_mcp_indexes
from slack_bot import app as slack_app
from slack_bot.delivery import ensure_delivery_indexes
from slack_bot.habits import ensure_habit_indexes
from slack_bot.pomodoro import ensure_pomodoro_indexes
from slack_bot.shared import ensure_shared_indexes

TEAM = "T_E2E"
BOT_USER = "U_BOT"
ADMIN = "U_ADMIN"
MEMBER = "U_MEMBER"
OTHER = "U_OTHER"
CHANNEL = "C_PRODUCT"
PRIVATE_CHANNEL = "C_PRIVATE"
BOT_TOKEN = "xoxb-slack-e2e-token"
APP_TOKEN = "xapp-slack-e2e-token"


@dataclass
class SlackResult:
    status: int
    response: object
    api_calls: list[dict]
    response_posts: list[dict]

    def api_calls_named(self, method: str) -> list[dict]:
        return [call for call in self.api_calls if call["method"] == method]

    def response_post(self) -> dict:
        if not self.response_posts:
            raise AssertionError("Slack did not receive a response_url post.")
        return self.response_posts[-1]["payload"]


class FakeSlackAPI:
    """Small stateful Slack Web API that keeps views, Home tabs and messages."""

    def __init__(self) -> None:
        self.base_url = ""
        self.root_url = ""
        self.api_calls: list[dict] = []
        self.response_posts: list[dict] = []
        self.views: dict[str, dict] = {}
        self.view_order: list[str] = []
        self.home_views: dict[str, dict] = {}
        self.messages: dict[str, dict] = {}
        self.users = {
            ADMIN: {
                "id": ADMIN,
                "team_id": TEAM,
                "name": "admin",
                "deleted": False,
                "is_bot": False,
                "is_app_user": False,
                "is_admin": True,
                "is_owner": False,
                "is_primary_owner": False,
            },
            MEMBER: {
                "id": MEMBER,
                "team_id": TEAM,
                "name": "member",
                "deleted": False,
                "is_bot": False,
                "is_app_user": False,
                "is_admin": False,
                "is_owner": False,
                "is_primary_owner": False,
            },
            OTHER: {
                "id": OTHER,
                "team_id": TEAM,
                "name": "other",
                "deleted": False,
                "is_bot": False,
                "is_app_user": False,
                "is_admin": False,
                "is_owner": False,
                "is_primary_owner": False,
            },
            BOT_USER: {
                "id": BOT_USER,
                "team_id": TEAM,
                "name": "productivity-bot",
                "deleted": False,
                "is_bot": True,
                "is_app_user": True,
                "is_admin": False,
                "is_owner": False,
                "is_primary_owner": False,
            },
        }
        self.channels = {
            CHANNEL: {
                "id": CHANNEL,
                "name": "product",
                "team_id": TEAM,
                "context_team_id": TEAM,
                "type": "public_channel",
                "is_channel": True,
                "is_member": True,
                "is_archived": False,
            },
            PRIVATE_CHANNEL: {
                "id": PRIVATE_CHANNEL,
                "name": "private-room",
                "team_id": TEAM,
                "context_team_id": TEAM,
                "type": "private_channel",
                "is_group": True,
                "is_private": True,
                "is_member": True,
                "is_archived": False,
            },
        }
        self.channel_members = {
            CHANNEL: [ADMIN, MEMBER, OTHER, BOT_USER],
            PRIVATE_CHANNEL: [ADMIN, BOT_USER],
        }
        self._event_counter = 0
        self._view_counter = 0
        self._message_counter = 0
        self._runner: web.AppRunner | None = None

    async def start(self) -> None:
        app = web.Application()
        app.router.add_route("*", "/api/{method}", self._handle_api)
        app.router.add_post("/responses/{token}", self._handle_response)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        sockets = site._server.sockets  # type: ignore[union-attr]
        port = sockets[0].getsockname()[1]
        self.root_url = f"http://127.0.0.1:{port}"
        self.base_url = f"{self.root_url}/api/"

    async def close(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    def response_url(self, tag: str) -> str:
        return f"{self.root_url}/responses/{tag}"

    def next_message_ts(self) -> str:
        self._message_counter += 1
        return f"1700000000.{self._message_counter:06d}"

    def latest_view(self, callback_id: str | None = None) -> dict:
        for view_id in reversed(self.view_order):
            view = self.views[view_id]
            if callback_id is None or view.get("callback_id") == callback_id:
                return copy.deepcopy(view)
        raise AssertionError(f"View not found: {callback_id or 'any'}")

    async def _handle_api(self, request: web.Request) -> web.Response:
        method = request.match_info["method"]
        payload: dict = dict(request.query)
        if request.can_read_body:
            raw = await request.text()
            if raw:
                if "json" in str(request.content_type or ""):
                    payload.update(json.loads(raw))
                else:
                    payload.update(
                        {
                            key: values[-1] if len(values) == 1 else values
                            for key, values in parse_qs(
                                raw, keep_blank_values=True
                            ).items()
                        }
                    )
        self.api_calls.append(
            {
                "method": method,
                "payload": copy.deepcopy(payload),
                "headers": dict(request.headers),
            }
        )
        handler_name = "api_" + method.replace(".", "_")
        handler = getattr(self, handler_name, None)
        if handler is None:
            return web.json_response(
                {"ok": False, "error": "unknown_method"}
            )
        result = handler(payload)
        if isinstance(result, web.StreamResponse):
            return result
        return web.json_response({"ok": True, **result})

    async def _handle_response(self, request: web.Request) -> web.Response:
        raw = await request.text()
        payload = json.loads(raw) if raw else {}
        self.response_posts.append(
            {
                "token": request.match_info["token"],
                "payload": payload,
            }
        )
        return web.json_response({"ok": True})

    def _error(self, error: str) -> web.Response:
        return web.json_response({"ok": False, "error": error})

    def api_auth_test(self, payload: dict) -> dict:
        return {
            "url": "https://e2e.slack.test/",
            "team": "E2E",
            "user": "productivity-bot",
            "team_id": TEAM,
            "user_id": BOT_USER,
            "bot_id": "B_E2E",
            "is_enterprise_install": False,
        }

    def api_users_info(self, payload: dict):
        user = self.users.get(str(payload.get("user") or ""))
        if user is None:
            return self._error("user_not_found")
        return {"user": copy.deepcopy(user)}

    def api_conversations_info(self, payload: dict):
        channel = self.channels.get(str(payload.get("channel") or ""))
        if channel is None:
            return self._error("channel_not_found")
        return {"channel": copy.deepcopy(channel)}

    def api_conversations_members(self, payload: dict):
        channel_id = str(payload.get("channel") or "")
        members = self.channel_members.get(channel_id)
        if members is None:
            return self._error("channel_not_found")
        return {
            "members": list(members),
            "response_metadata": {"next_cursor": ""},
        }

    def api_conversations_list(self, payload: dict) -> dict:
        types = {
            value
            for value in str(
                payload.get("types") or "public_channel,private_channel"
            ).split(",")
            if value
        }
        exclude_archived = str(
            payload.get("exclude_archived", "")
        ).lower() in {"1", "true"}
        channels = [
            copy.deepcopy(channel)
            for channel in self.channels.values()
            if channel.get("type") in types
            and not (
                exclude_archived and channel.get("is_archived") is True
            )
        ]
        return {
            "channels": channels,
            "response_metadata": {"next_cursor": ""},
        }

    def api_views_open(self, payload: dict):
        if not str(payload.get("trigger_id") or "").strip():
            return self._error("invalid_trigger_id")
        self._view_counter += 1
        view_id = f"V{self._view_counter:06d}"
        view = copy.deepcopy(payload.get("view") or {})
        view["id"] = view_id
        view.setdefault("team_id", TEAM)
        self.views[view_id] = view
        self.view_order.append(view_id)
        return {"view": copy.deepcopy(view)}

    def api_views_update(self, payload: dict):
        view_id = str(payload.get("view_id") or "")
        if view_id not in self.views:
            return self._error("view_not_found")
        view = copy.deepcopy(payload.get("view") or {})
        view["id"] = view_id
        self.views[view_id] = view
        return {"view": copy.deepcopy(view)}

    def api_views_publish(self, payload: dict):
        user_id = str(payload.get("user_id") or "")
        view = copy.deepcopy(payload.get("view") or {})
        self.home_views[user_id] = view
        return {"view": copy.deepcopy(view)}

    def api_chat_postMessage(self, payload: dict) -> dict:
        channel = str(payload.get("channel") or "")
        ts = self.next_message_ts()
        message = {
            "type": "message",
            "channel": channel,
            "ts": ts,
            "text": payload.get("text", ""),
            "blocks": copy.deepcopy(payload.get("blocks") or []),
        }
        if payload.get("thread_ts"):
            message["thread_ts"] = payload["thread_ts"]
        self.messages[ts] = message
        return {
            "channel": channel,
            "ts": ts,
            "message": copy.deepcopy(message),
        }

    def api_chat_update(self, payload: dict):
        channel = str(payload.get("channel") or "")
        ts = str(payload.get("ts") or "")
        if ts not in self.messages:
            return self._error("message_not_found")
        message = self.messages[ts]
        message["channel"] = channel
        message["text"] = payload.get("text", "")
        message["blocks"] = copy.deepcopy(payload.get("blocks") or [])
        return {
            "channel": channel,
            "ts": ts,
            "text": message["text"],
            "message": copy.deepcopy(message),
        }


class SlackHarness:
    def __init__(self, mongo_uri: str | None = None) -> None:
        self.mongo_uri = (
            mongo_uri
            or os.environ.get("MCP_TEST_MONGO_URI", "").strip()
        )
        if not self.mongo_uri:
            raise RuntimeError(
                "Set MCP_TEST_MONGO_URI to a disposable MongoDB instance."
            )
        self.fake = FakeSlackAPI()
        self.client: MongoClient | None = None
        self.db = None
        self.web_client: AsyncWebClient | None = None
        self.app = None
        self._trigger_counter = 0

    async def start(self) -> "SlackHarness":
        try:
            await self.fake.start()
            settings = SlackSettings(
                _env_file=None,
                mongo_uri=self.mongo_uri,
                slack_bot_token=BOT_TOKEN,
                slack_app_token=APP_TOKEN,
            )
            self.client = MongoClient(
                self.mongo_uri, serverSelectionTimeoutMS=5000
            )
            self.db = self.client[f"slack_e2e_test_{uuid4().hex}"]
            for ensure_indexes in (
                ensure_mcp_indexes,
                ensure_delivery_indexes,
                ensure_habit_indexes,
                ensure_pomodoro_indexes,
                ensure_shared_indexes,
            ):
                await asyncio.to_thread(ensure_indexes, self.db)
            self.web_client = AsyncWebClient(
                token=BOT_TOKEN,
                base_url=self.fake.base_url,
                timeout=5,
                retry_handlers=[],
            )
            self.app = slack_app.create_app(
                settings,
                self.db,
                client=self.web_client,
                # Wait for post-ack work so assertions are deterministic.
                process_before_response=True,
            )
            return self
        except Exception:
            await self.close()
            raise

    async def close(self) -> None:
        try:
            if self.client is not None and self.db is not None:
                await asyncio.to_thread(
                    self.client.drop_database,
                    self.db.name,
                )
        finally:
            if self.client is not None:
                self.client.close()
            await self.fake.close()

    async def __aenter__(self) -> "SlackHarness":
        return await self.start()

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    def next_trigger_id(self) -> str:
        self._trigger_counter += 1
        return f"1700000000.{self._trigger_counter:06d}"

    def user(self, user_id: str) -> dict:
        return copy.deepcopy(self.fake.users[user_id])

    def channel(self, channel_id: str) -> dict:
        info = self.fake.channels[channel_id]
        return {"id": channel_id, "name": info["name"]}

    async def dispatch(self, payload: dict) -> SlackResult:
        api_offset = len(self.fake.api_calls)
        response_offset = len(self.fake.response_posts)
        bolt_response = await self.app.async_dispatch(
            AsyncBoltRequest(mode="socket_mode", body=payload)
        )
        return SlackResult(
            status=bolt_response.status,
            response=self._decode_response(bolt_response),
            api_calls=self.fake.api_calls[api_offset:],
            response_posts=self.fake.response_posts[response_offset:],
        )

    def _decode_response(self, response: BoltResponse):
        if not response.body:
            return None
        try:
            return json.loads(response.body)
        except (TypeError, ValueError):
            return response.body

    async def command(
        self,
        text: str,
        *,
        user: str = ADMIN,
        channel: str = CHANNEL,
        trigger_id: str | None = None,
    ) -> SlackResult:
        trigger = trigger_id or self.next_trigger_id()
        payload = {
            "command": "/pbot",
            "text": text,
            "team_id": TEAM,
            "team_domain": "e2e",
            "channel_id": channel,
            "channel_name": self.fake.channels[channel]["name"],
            "user_id": user,
            "user_name": self.fake.users[user]["name"],
            "api_app_id": "A_E2E",
            "trigger_id": trigger,
            "response_url": self.fake.response_url(f"command-{trigger}"),
            "enterprise_id": None,
            "is_enterprise_install": False,
        }
        return await self.dispatch(payload)

    async def shortcut(
        self,
        callback_id: str,
        *,
        user: str = ADMIN,
        channel: str = CHANNEL,
        message_text: str = "",
        message_ts: str | None = None,
    ) -> SlackResult:
        trigger = self.next_trigger_id()
        payload = {
            "type": "message_action",
            "callback_id": callback_id,
            "team": {"id": TEAM, "domain": "e2e"},
            "user": self.user(user),
            "channel": self.channel(channel),
            "message": {
                "type": "message",
                "user": user,
                "text": message_text,
                "ts": message_ts or self.fake.next_message_ts(),
            },
            "trigger_id": trigger,
            "response_url": self.fake.response_url(f"shortcut-{trigger}"),
            "api_app_id": "A_E2E",
        }
        return await self.dispatch(payload)

    async def submit_modal(
        self,
        view: dict,
        *,
        user: str = ADMIN,
    ) -> SlackResult:
        payload = {
            "type": "view_submission",
            "team": {"id": TEAM, "domain": "e2e"},
            "user": self.user(user),
            "api_app_id": "A_E2E",
            "trigger_id": self.next_trigger_id(),
            "view": copy.deepcopy(view),
        }
        return await self.dispatch(payload)

    async def click(
        self,
        action: dict,
        *,
        user: str = ADMIN,
        channel: str = CHANNEL,
        blocks: list[dict] | None = None,
    ) -> SlackResult:
        message_ts = self.fake.next_message_ts()
        message = {
            "type": "message",
            "ts": message_ts,
            "user": user,
            "text": "",
            "blocks": copy.deepcopy(blocks or []),
        }
        payload = {
            "type": "block_actions",
            "team": {"id": TEAM, "domain": "e2e"},
            "user": self.user(user),
            "api_app_id": "A_E2E",
            "channel": self.channel(channel),
            "container": {
                "type": "message",
                "message_ts": message_ts,
                "channel_id": channel,
                "is_ephemeral": False,
            },
            "message": message,
            "trigger_id": self.next_trigger_id(),
            "response_url": self.fake.response_url(f"action-{message_ts}"),
            "actions": [copy.deepcopy(action)],
        }
        return await self.dispatch(payload)

    async def open_home(self, *, user: str = ADMIN) -> SlackResult:
        payload = {
            "type": "event_callback",
            "team_id": TEAM,
            "api_app_id": "A_E2E",
            "event_id": f"Ev{uuid4().hex[:12]}",
            "event_time": 1700000000,
            "event": {
                "type": "app_home_opened",
                "user": user,
                "channel": f"D{user}",
                "tab": "home",
                "event_ts": f"1700000000.{self._trigger_counter:06d}",
            },
            "authorizations": [
                {
                    "enterprise_id": None,
                    "team_id": TEAM,
                    "user_id": user,
                    "is_bot": False,
                    "is_enterprise_install": False,
                }
            ],
        }
        return await self.dispatch(payload)


def build_modal_submission(
    modal: dict,
    values: dict[str, object] | None = None,
) -> dict:
    """Fill visible input blocks the way Slack submits modal state."""

    overrides = values or {}
    submitted = copy.deepcopy(modal)
    state_values: dict[str, dict] = {}
    seen: set[str] = set()
    for block in modal.get("blocks") or []:
        if block.get("type") != "input":
            continue
        element = block.get("element") or {}
        block_id = block.get("block_id")
        action_id = element.get("action_id")
        if not block_id or not action_id:
            continue
        seen.add(block_id)
        override = overrides.get(block_id)
        element_type = element.get("type")
        if element_type == "plain_text_input":
            state_values[block_id] = {
                action_id: {
                    "type": element_type,
                    "value": (
                        override
                        if isinstance(override, str)
                        else element.get("initial_value", "")
                    ),
                }
            }
        elif element_type == "static_select":
            options = element.get("options") or []
            selected = element.get("initial_option")
            if isinstance(override, str):
                selected = next(
                    (
                        option
                        for option in options
                        if option.get("value") == override
                    ),
                    None,
                )
                if selected is None:
                    raise AssertionError(
                        f"No option {override!r} in {block_id}."
                    )
            if selected is None and options:
                selected = options[0]
            state_values[block_id] = {
                action_id: {
                    "type": element_type,
                    "selected_option": copy.deepcopy(selected),
                }
            }
        elif element_type == "datepicker":
            selected_date = (
                override
                if isinstance(override, str)
                else element.get("initial_date")
            )
            state_values[block_id] = {
                action_id: {
                    "type": element_type,
                    "selected_date": selected_date,
                }
            }
        elif element_type == "timepicker":
            selected_time = (
                override
                if isinstance(override, str)
                else element.get("initial_time")
            )
            state_values[block_id] = {
                action_id: {
                    "type": element_type,
                    "selected_time": selected_time,
                }
            }
        elif element_type == "checkboxes":
            options = element.get("options") or []
            if isinstance(override, bool):
                selected = options if override else []
            elif isinstance(override, list):
                selected = [
                    option
                    for option in options
                    if option.get("value") in override
                ]
            else:
                selected = element.get("initial_options") or []
            state_values[block_id] = {
                action_id: {
                    "type": element_type,
                    "selected_options": copy.deepcopy(selected),
                }
            }
    unknown = set(overrides) - seen
    if unknown:
        raise AssertionError(f"Unknown modal blocks: {sorted(unknown)}")
    submitted["state"] = {"values": state_values}
    return submitted


def find_action(
    blocks: list[dict],
    action_id: str,
) -> dict:
    for block in blocks or []:
        for element in block.get("elements") or []:
            if element.get("action_id") == action_id:
                return copy.deepcopy(element)
    raise AssertionError(f"Slack action not found: {action_id}")


def blocks_text(blocks: list[dict]) -> str:
    return json.dumps(blocks or [], ensure_ascii=False)
