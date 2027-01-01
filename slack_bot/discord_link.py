from __future__ import annotations

import asyncio
import json

from bson import ObjectId
from pymongo.errors import PyMongoError
from slack_sdk.errors import SlackApiError

from services.connected_todos import (
    MAX_PAGE,
    MAX_REVISION,
    RECONNECT_MESSAGE,
    TASK_CHANGED_MESSAGE,
    TITLE_ERROR as CONNECTED_TITLE_ERROR,
    add_connected,
    complete_connected,
    connected_page,
)
from services.slack_discord_links import (
    approve,
    disconnect,
    issue,
    link_for,
)
from services.todo_service import TodoValidationError
from slack_bot.identity import verified_slack_identity


ACTION_LINK_CONNECT = "slack_discord_connect"
ACTION_LINK_CHECK = "slack_discord_check"
ACTION_LINK_CONFIRM = "slack_discord_confirm"
ACTION_LINK_CANCEL = "slack_discord_cancel"
ACTION_LINK_DISCONNECT = "slack_discord_disconnect"
ACTION_CONNECTED_OPEN = "open_connected_list"
ACTION_CONNECTED_ADD = "add_connected_task"
ACTION_CONNECTED_REFRESH = "refresh_connected_list"
ACTION_CONNECTED_PREV = "previous_connected_page"
ACTION_CONNECTED_NEXT = "next_connected_page"
ACTION_CONNECTED_COMPLETE = "complete_connected_task"
MODAL_CONNECTED_ADD = "add_connected_task_modal"
CONNECTED_TITLE_BLOCK_ID = "connected_title_block"
CONNECTED_TITLE_ACTION_ID = "connected_title"
CONNECTED_TITLE_ERROR = "Provide a single-line title of 1 to 100 characters."

_STATUS_LABELS = {
    "todo": "To do",
    "in_progress": "In progress",
    "done": "Done",
}
_SCOPE_TEXT = (
    "Slack can see current and future task titles and statuses, add task "
    "titles, and complete eligible tasks."
)
_ACK_DB_TIMEOUT = 2.0


def _button(
    label: str,
    action_id: str,
    *,
    value: dict | None = None,
    style: str | None = None,
) -> dict:
    button = {
        "type": "button",
        "text": {"type": "plain_text", "text": label},
        "action_id": action_id,
    }
    if value is not None:
        button["value"] = json.dumps(value, separators=(",", ":"), sort_keys=True)
    if style is not None:
        button["style"] = style
    return button


def _control_value(payload: dict) -> str:
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def _parse_control(raw: object) -> dict | None:
    if not isinstance(raw, str) or not raw or len(raw) > 1000:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _object_id(value: object) -> ObjectId | None:
    if (
        not isinstance(value, str)
        or len(value) != 24
        or any(character not in "0123456789abcdefABCDEF" for character in value)
    ):
        return None
    return ObjectId(value)


def _page(value: object, *, default: int = 0) -> int | None:
    if value is None:
        return default
    if type(value) is not int or not 0 <= value <= MAX_PAGE:
        return None
    return value


def parse_key_control(raw: object) -> tuple[ObjectId, int] | None:
    payload = _parse_control(raw)
    if payload is None:
        return None
    key = _object_id(payload.get("key"))
    page = _page(payload.get("page"))
    if key is None or page is None:
        return None
    return key, page


def parse_complete_control(
    raw: object,
) -> tuple[ObjectId, int, ObjectId, int] | None:
    payload = _parse_control(raw)
    if payload is None:
        return None
    key = _object_id(payload.get("key"))
    task = _object_id(payload.get("task"))
    page = _page(payload.get("page"))
    revision = payload.get("revision")
    if (
        key is None
        or task is None
        or page is None
        or type(revision) is not int
        or not 0 <= revision <= MAX_REVISION
    ):
        return None
    return key, page, task, revision


def parse_connected_metadata(raw: object) -> tuple[ObjectId, int] | None:
    return parse_key_control(raw)


def _section(text: str, *, block_id: str | None = None) -> dict:
    block = {
        "type": "section",
        "text": {"type": "plain_text", "text": text},
    }
    if block_id is not None:
        block["block_id"] = block_id
    return block


def _context(text: str) -> dict:
    return {
        "type": "context",
        "elements": [{"type": "plain_text", "text": text}],
    }


def link_loading_view() -> dict:
    return {
        "type": "modal",
        "title": {"type": "plain_text", "text": "Connect Discord"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            _section("Generating a private connection code...")
        ],
    }


def link_code_view(code: str) -> dict:
    return {
        "type": "modal",
        "title": {"type": "plain_text", "text": "Connect Discord"},
        "close": {"type": "plain_text", "text": "Close"},
        "blocks": [
            _section("Connection code", block_id="connection_code_label"),
            _section(code, block_id="connection_code"),
            _context(
                "Open Discord, run /info, choose Slack connection, then Enter "
                "code. This code expires in 10 minutes and works once. "
                "If it is lost, start again from Slack Home."
            ),
        ],
    }


def _link_error_view(message: str) -> dict:
    return {
        "type": "modal",
        "title": {"type": "plain_text", "text": "Connect Discord"},
        "close": {"type": "plain_text", "text": "Close"},
        "blocks": [_section(message)],
    }


def home_link_blocks(link: dict | None) -> list[dict]:
    blocks: list[dict] = [{"type": "divider"}]
    if link is None:
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        "*Discord connection*\nConnect one Discord personal "
                        "list to browse, add, and complete tasks here."
                    ),
                },
            }
        )
        blocks.append(
            {
                "type": "actions",
                "block_id": "discord_connection_actions",
                "elements": [
                    _button(
                        "Connect Discord",
                        ACTION_LINK_CONNECT,
                        style="primary",
                    )
                ],
            }
        )
        return blocks

    key = str(link.get("_id"))
    state = link.get("state")
    discord_id = link.get("discord_id")
    if state == "issued":
        text = (
            "*Discord connection*\nWaiting for a Discord connection. "
            "Open Discord, run `/info`, choose Slack connection, and enter "
            "your private code. The code expires in 10 minutes."
        )
        elements = [
            _button("Check connection", ACTION_LINK_CHECK),
            _button("Start over", ACTION_LINK_CONNECT),
        ]
    elif state == "claimed":
        text = (
            "*Discord connection*\nDiscord user "
            f"`{discord_id}` entered your code. Choose an existing personal "
            "list in Discord, then check connection."
        )
        elements = [
            _button("Check connection", ACTION_LINK_CHECK),
            _button("Start over", ACTION_LINK_CONNECT),
            _button(
                "Cancel",
                ACTION_LINK_CANCEL,
                value={"key": key},
                style="danger",
            ),
        ]
    elif state == "awaiting":
        text = (
            "*Discord connection*\nDiscord user "
            f"`{discord_id}` selected a personal list. If you confirm, "
            f"{_SCOPE_TEXT} Nothing has been shared yet."
        )
        elements = [
            _button(
                "Confirm",
                ACTION_LINK_CONFIRM,
                value={"key": key},
                style="primary",
            ),
            _button("Check connection", ACTION_LINK_CHECK),
            _button(
                "Cancel",
                ACTION_LINK_CANCEL,
                value={"key": key},
                style="danger",
            ),
        ]
    elif state == "active":
        text = (
            "*Discord connection*\nConnected to a Discord personal list for "
            f"user `{discord_id}`. {_SCOPE_TEXT}"
        )
        elements = [
            _button(
                "Open connected list",
                ACTION_CONNECTED_OPEN,
                value={"key": key, "page": 0},
                style="primary",
            ),
            _button(
                "Add to connected list",
                ACTION_CONNECTED_ADD,
                value={"key": key, "page": 0},
            ),
            _button(
                "Disconnect",
                ACTION_LINK_DISCONNECT,
                value={"key": key},
                style="danger",
            ),
        ]
    else:
        text = "*Discord connection*\nConnection changed. Open Home to refresh."
        elements = [
            _button("Check connection", ACTION_LINK_CHECK),
            _button("Connect Discord", ACTION_LINK_CONNECT),
        ]
    blocks.append(
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": text},
        }
    )
    blocks.append(
        {
            "type": "actions",
            "block_id": "discord_connection_actions",
            "elements": elements,
        }
    )
    return blocks


def connected_listing_view(
    key: ObjectId,
    rows: list[dict],
    page: int,
    has_more: bool,
) -> dict:
    blocks: list[dict] = [
        _context(
            f"Connected Discord list · page {page + 1} · titles and statuses only"
        )
    ]
    if not rows:
        blocks.append(_section("No tasks in this connected list."))
    for row in rows:
        task_id = row.get("_id")
        if not isinstance(task_id, ObjectId):
            continue
        title = str(row.get("title") or "(untitled task)")
        raw_status = row.get("status")
        status_label = _STATUS_LABELS.get(
            raw_status,
            str(raw_status or "To do").replace("_", " "),
        )
        task_key = str(task_id)
        blocks.append(
            _section(
                f"{title}\nStatus: {status_label}",
                block_id=f"connected_row_{task_key}",
            )
        )
        revision = row.get("revision")
        if (
            row.get("can_complete") is True
            and type(revision) is int
            and 0 <= revision <= MAX_REVISION
        ):
            blocks.append(
                {
                    "type": "actions",
                    "block_id": f"connected_actions_{task_key}",
                    "elements": [
                        _button(
                            "Complete",
                            ACTION_CONNECTED_COMPLETE,
                            value={
                                "key": str(key),
                                "page": page,
                                "task": task_key,
                                "revision": revision,
                            },
                            style="primary",
                        )
                    ],
                }
            )
        elif raw_status != "done":
            blocks.append(
                _context("Complete this task in Discord.")
            )
    footer: list[dict] = [
        _button(
            "Add task",
            ACTION_CONNECTED_ADD,
            value={"key": str(key), "page": page},
        ),
        _button(
            "Refresh",
            ACTION_CONNECTED_REFRESH,
            value={"key": str(key), "page": page},
        ),
    ]
    if page > 0:
        footer.append(
            _button(
                "Previous",
                ACTION_CONNECTED_PREV,
                value={"key": str(key), "page": page - 1},
            )
        )
    if has_more:
        footer.append(
            _button(
                "Next",
                ACTION_CONNECTED_NEXT,
                value={"key": str(key), "page": page + 1},
            )
        )
    blocks.append(
        {
            "type": "actions",
            "block_id": "connected_footer",
            "elements": footer[:5],
        }
    )
    return {
        "type": "modal",
        "title": {"type": "plain_text", "text": "Connected list"},
        "close": {"type": "plain_text", "text": "Close"},
        "blocks": blocks,
    }


def connected_loading_view() -> dict:
    return {
        "type": "modal",
        "title": {"type": "plain_text", "text": "Connected list"},
        "close": {"type": "plain_text", "text": "Close"},
        "blocks": [_section("Loading connected list...")],
    }


def connected_recovery_view(
    message: str,
    *,
    key: ObjectId | None = None,
    page: int = 0,
) -> dict:
    blocks: list[dict] = [_section(message)]
    if key is not None:
        blocks.append(
            {
                "type": "actions",
                "block_id": "connected_recovery_actions",
                "elements": [
                    _button(
                        "Refresh",
                        ACTION_CONNECTED_REFRESH,
                        value={"key": str(key), "page": page},
                    )
                ],
            }
        )
    return {
        "type": "modal",
        "title": {"type": "plain_text", "text": "Connected list"},
        "close": {"type": "plain_text", "text": "Close"},
        "blocks": blocks,
    }


def connected_add_modal_view(key: ObjectId, page: int) -> dict:
    return {
        "type": "modal",
        "callback_id": MODAL_CONNECTED_ADD,
        "private_metadata": _control_value(
            {"key": str(key), "page": page}
        ),
        "title": {"type": "plain_text", "text": "Add to connected list"},
        "submit": {"type": "plain_text", "text": "Add task"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "input",
                "block_id": CONNECTED_TITLE_BLOCK_ID,
                "label": {"type": "plain_text", "text": "Task title"},
                "hint": {
                    "type": "plain_text",
                    "text": (
                        "This title will be visible in Discord and to linked "
                        "MCP clients. 1 to 100 characters, on one line."
                    ),
                },
                "element": {
                    "type": "plain_text_input",
                    "action_id": CONNECTED_TITLE_ACTION_ID,
                    "min_length": 1,
                    "max_length": 100,
                    "placeholder": {"type": "plain_text", "text": "Task title"},
                },
            }
        ],
    }


def submitted_connected_title(view: object) -> str:
    if not isinstance(view, dict):
        return ""
    try:
        value = view["state"]["values"][CONNECTED_TITLE_BLOCK_ID][
            CONNECTED_TITLE_ACTION_ID
        ]["value"]
    except (KeyError, TypeError):
        return ""
    return value if isinstance(value, str) else ""


def _trigger_id(body: object) -> str | None:
    if not isinstance(body, dict):
        return None
    trigger = body.get("trigger_id")
    if not isinstance(trigger, str) or not trigger.strip():
        return None
    return trigger.strip()


def _view_location(body: object) -> tuple[str | None, str | None]:
    if not isinstance(body, dict):
        return None, None
    view = body.get("view")
    if not isinstance(view, dict):
        return None, None
    view_id = view.get("id")
    view_hash = view.get("hash")
    return (
        view_id if isinstance(view_id, str) and view_id else None,
        view_hash if isinstance(view_hash, str) and view_hash else None,
    )


def _response_view(response: object) -> tuple[str | None, str | None]:
    data = getattr(response, "data", response)
    if not isinstance(data, dict):
        return None, None
    view = data.get("view")
    if not isinstance(view, dict):
        return None, None
    view_id = view.get("id")
    view_hash = view.get("hash")
    return (
        view_id if isinstance(view_id, str) and view_id else None,
        view_hash if isinstance(view_hash, str) and view_hash else None,
    )


async def _respond_private(respond, text: str) -> None:
    if respond is None:
        return
    try:
        await respond(response_type="ephemeral", text=text)
    except Exception:
        pass


async def _open_loading(client, trigger_id: str, view: dict):
    try:
        response = await client.views_open(trigger_id=trigger_id, view=view)
    except SlackApiError:
        return None
    return response


async def _replace_view(
    client,
    view_id: str | None,
    view_hash: str | None,
    view: dict,
    *,
    trigger_id: str | None = None,
) -> bool:
    if client is None:
        return False
    if view_id:
        kwargs = {"view_id": view_id, "view": view}
        if view_hash:
            kwargs["hash"] = view_hash
        try:
            await client.views_update(**kwargs)
            return True
        except (SlackApiError, ValueError):
            if view_hash:
                try:
                    await client.views_update(view_id=view_id, view=view)
                    return True
                except (SlackApiError, ValueError):
                    return False
            return False
    if trigger_id:
        try:
            await client.views_open(trigger_id=trigger_id, view=view)
            return True
        except SlackApiError:
            return False
    return False


async def _publish_link_home(client, db, team: str, user: str) -> None:
    if client is None:
        return
    from slack_bot.home import publish_home

    await publish_home(client, db, team, user, discord_linking=True)


def register_link_actions(app, db) -> None:
    if db is None:
        return

    @app.action(ACTION_LINK_CONNECT)
    async def handle_link_connect(
        ack,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        trigger = _trigger_id(body)
        if client is None or trigger is None:
            await _respond_private(
                respond,
                "Couldn't open the Discord connection. Try again from Home.",
            )
            return
        opened = await _open_loading(client, trigger, link_loading_view())
        if opened is None:
            await _respond_private(
                respond,
                "Couldn't open the Discord connection. Try again from Home.",
            )
            return
        view_id, view_hash = _response_view(opened)
        try:
            _key, code = await asyncio.to_thread(issue, db, team, user)
        except TodoValidationError as exc:
            message = str(exc) or "Couldn't start a Discord connection. Try again."
            await _replace_view(
                client,
                view_id,
                view_hash,
                _link_error_view(message),
                trigger_id=trigger,
            )
            return
        except PyMongoError:
            await _replace_view(
                client,
                view_id,
                view_hash,
                _link_error_view(
                    "Connection storage is unavailable. Try again later."
                ),
                trigger_id=trigger,
            )
            return
        shown = await _replace_view(
            client,
            view_id,
            view_hash,
            link_code_view(code),
            trigger_id=trigger,
        )
        if not shown:
            await _respond_private(
                respond,
                "Couldn't show the connection code. Open Home and try again.",
            )

    @app.action(ACTION_LINK_CHECK)
    async def handle_link_check(
        ack,
        context,
        client=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        await _publish_link_home(client, db, team, user)

    @app.action(ACTION_LINK_CONFIRM)
    async def handle_link_confirm(
        ack,
        action,
        context,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_key_control(raw_value)
        if parsed is None:
            await _respond_private(
                respond,
                "That connection request changed. Open Slack Home and try again.",
            )
            await _publish_link_home(client, db, team, user)
            return
        key, _page_value = parsed
        try:
            approved = await asyncio.to_thread(
                approve, db, key, team, user
            )
        except (TodoValidationError, PyMongoError):
            approved = False
        if not approved:
            await _respond_private(
                respond,
                "That connection request expired or changed. Open Slack Home to reconnect.",
            )
        await _publish_link_home(client, db, team, user)

    @app.action(ACTION_LINK_CANCEL)
    @app.action(ACTION_LINK_DISCONNECT)
    async def handle_link_disconnect(
        ack,
        action,
        context,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_key_control(raw_value)
        if parsed is None:
            await _respond_private(
                respond,
                "That connection changed. Open Slack Home and try again.",
            )
            await _publish_link_home(client, db, team, user)
            return
        key, _page_value = parsed
        try:
            removed = await asyncio.to_thread(
                disconnect, db, key, slack=(team, user)
            )
        except TodoValidationError as exc:
            await _respond_private(
                respond,
                str(exc) or "Connection changed. Try again.",
            )
        except PyMongoError:
            await _respond_private(
                respond,
                "Connection storage is unavailable. Try again.",
            )
        else:
            if not removed:
                await _respond_private(
                    respond,
                    "That connection already changed or was disconnected.",
                )
        await _publish_link_home(client, db, team, user)

    @app.action(ACTION_CONNECTED_OPEN)
    async def handle_connected_open(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_key_control(raw_value)
        if parsed is None:
            await _respond_private(
                respond,
                "Connected list changed. Reconnect from Slack Home.",
            )
            return
        key, page = parsed
        trigger = _trigger_id(body)
        if client is None or trigger is None:
            await _respond_private(
                respond,
                "Couldn't open the connected list. Try again from Home.",
            )
            return
        opened = await _open_loading(client, trigger, connected_loading_view())
        if opened is None:
            await _respond_private(
                respond,
                "Couldn't open the connected list. Try again from Home.",
            )
            return
        view_id, view_hash = _response_view(opened)
        try:
            rows, has_more = await asyncio.to_thread(
                connected_page, db, (team, user), key, page
            )
        except TodoValidationError as exc:
            view = connected_recovery_view(
                str(exc) or RECONNECT_MESSAGE,
                key=key,
                page=page,
            )
        except PyMongoError:
            view = connected_recovery_view(
                "Connected list is unavailable right now. Refresh and retry.",
                key=key,
                page=page,
            )
        else:
            view = connected_listing_view(key, rows, page, has_more)
        shown = await _replace_view(
            client, view_id, view_hash, view, trigger_id=trigger
        )
        if not shown:
            await _respond_private(
                respond,
                "Couldn't show the connected list. Open Home and try again.",
            )

    @app.action(ACTION_CONNECTED_REFRESH)
    @app.action(ACTION_CONNECTED_PREV)
    @app.action(ACTION_CONNECTED_NEXT)
    async def handle_connected_navigation(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_key_control(raw_value)
        view_id, view_hash = _view_location(body)
        if parsed is None:
            await _respond_private(
                respond,
                "Connected list changed. Reconnect from Slack Home.",
            )
            return
        key, page = parsed
        try:
            rows, has_more = await asyncio.to_thread(
                connected_page, db, (team, user), key, page
            )
            if page > 0 and not rows:
                page = 0
                rows, has_more = await asyncio.to_thread(
                    connected_page, db, (team, user), key, page
                )
        except TodoValidationError as exc:
            view = connected_recovery_view(
                str(exc) or RECONNECT_MESSAGE,
                key=None,
                page=page,
            )
        except PyMongoError:
            view = connected_recovery_view(
                "Connected list is unavailable right now. Refresh and retry.",
                key=key,
                page=page,
            )
        else:
            view = connected_listing_view(key, rows, page, has_more)
        if not await _replace_view(
            client, view_id, view_hash, view
        ):
            await _respond_private(
                respond,
                "Connected list changed. Reopen it from Slack Home.",
            )

    @app.action(ACTION_CONNECTED_COMPLETE)
    async def handle_connected_complete(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_complete_control(raw_value)
        view_id, view_hash = _view_location(body)
        if parsed is None:
            await _respond_private(
                respond,
                "Connected list changed. Reopen it from Slack Home.",
            )
            return
        key, page, task_id, revision = parsed
        try:
            await asyncio.to_thread(
                complete_connected,
                db,
                (team, user),
                key,
                task_id,
                revision,
            )
            rows, has_more = await asyncio.to_thread(
                connected_page, db, (team, user), key, page
            )
            if page > 0 and not rows:
                page = 0
                rows, has_more = await asyncio.to_thread(
                    connected_page, db, (team, user), key, page
                )
        except TodoValidationError as exc:
            message = str(exc) or TASK_CHANGED_MESSAGE
            if message == RECONNECT_MESSAGE:
                view = connected_recovery_view(message, key=None, page=page)
            else:
                view = connected_recovery_view(
                    TASK_CHANGED_MESSAGE,
                    key=key,
                    page=page,
                )
        except PyMongoError:
            view = connected_recovery_view(
                "Completion is unconfirmed. Refresh before retrying.",
                key=key,
                page=page,
            )
        else:
            view = connected_listing_view(key, rows, page, has_more)
        if not await _replace_view(client, view_id, view_hash, view):
            await _respond_private(
                respond,
                "Connected list changed. Reopen it from Slack Home.",
            )

    @app.action(ACTION_CONNECTED_ADD)
    async def handle_connected_add_open(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_key_control(raw_value)
        trigger = _trigger_id(body)
        if parsed is None or client is None or trigger is None:
            await _respond_private(
                respond,
                "Couldn't open the task form. Try again from Slack Home.",
            )
            return
        key, page = parsed
        try:
            await client.views_open(
                trigger_id=trigger,
                view=connected_add_modal_view(key, page),
            )
        except SlackApiError:
            await _respond_private(
                respond,
                "Couldn't open the task form. Try again from Slack Home.",
            )

    @app.view(MODAL_CONNECTED_ADD)
    async def handle_connected_add_submit(
        ack,
        view,
        context,
        body=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        raw_metadata = view.get("private_metadata") if isinstance(view, dict) else None
        parsed = parse_connected_metadata(raw_metadata)
        title = submitted_connected_title(view)
        if parsed is None:
            await ack(
                response_action="errors",
                errors={
                    CONNECTED_TITLE_BLOCK_ID: (
                        "Connection changed. Close this form and reopen it "
                        "from Slack Home."
                    )
                },
            )
            return
        if (
            not title
            or "\n" in title
            or "\r" in title
            or not 1 <= len(title.strip()) <= 100
        ):
            await ack(
                response_action="errors",
                errors={CONNECTED_TITLE_BLOCK_ID: CONNECTED_TITLE_ERROR},
            )
            return
        view_id = view.get("id") if isinstance(view, dict) else None
        if not isinstance(view_id, str) or not view_id:
            view_id = _view_location(body)[0]
        if not isinstance(view_id, str) or not view_id or len(view_id) > 200:
            await ack(
                response_action="errors",
                errors={
                    CONNECTED_TITLE_BLOCK_ID: (
                        "Could not save this form. Close it and reopen from "
                        "Slack Home."
                    )
                },
            )
            return
        key, _page_value = parsed
        try:
            await asyncio.wait_for(
                asyncio.to_thread(
                    add_connected,
                    db,
                    (team, user),
                    key,
                    view_id,
                    title,
                ),
                timeout=_ACK_DB_TIMEOUT,
            )
        except TodoValidationError as exc:
            await ack(
                response_action="errors",
                errors={
                    CONNECTED_TITLE_BLOCK_ID: (
                        str(exc) or "Couldn't add this task. Try again."
                    )
                },
            )
            return
        except (asyncio.TimeoutError, PyMongoError):
            await ack(
                response_action="errors",
                errors={
                    CONNECTED_TITLE_BLOCK_ID: (
                        "Save is unconfirmed. Close this form, refresh the "
                        "connected list, and check before retrying."
                    )
                },
            )
            return
        await ack()
