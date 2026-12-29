from __future__ import annotations

import asyncio
import hashlib
import logging

from pymongo import MongoClient
from pymongo.database import Database
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp

from config.mongo_env import DEFAULT_MONGO_DB
from config.slack_env import SlackConfigError, SlackSettings, load_settings
from services.todo_service import TodoValidationError, ensure_mcp_indexes
from slack_bot.home import publish_home
from slack_bot.identity import owner, verified_slack_identity
from slack_bot.todos import (
    ACTION_COMPLETE_TODO,
    ACTION_NEXT_PAGE,
    ACTION_PREV_PAGE,
    MODAL_ADD_TODO,
    SHORTCUT_ADD_TODO,
    SOURCE_HOME,
    SOURCE_LIST,
    TITLE_BLOCK_ID,
    TITLE_ERROR,
    add_modal_view,
    capture,
    complete_personal,
    escape_slack_text,
    is_valid_title,
    open_tasks_page,
    parse_complete_action,
    parse_modal_metadata,
    parse_page_action,
    submitted_modal_title,
    todo_blocks,
)

logger = logging.getLogger(__name__)

HELP_TEXT = (
    "Productivity Bot help: /pbot, /pbot help, /pbot add [title], or /pbot list. "
    "Use the Add to Personal Todo message shortcut. "
    "Open App Home for your private dashboard."
)


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # Slack SDK logs can include request payloads and response URLs.
    for name in ("slack_bolt", "slack_sdk"):
        sdk_logger = logging.getLogger(name)
        sdk_logger.handlers = [logging.NullHandler()]
        sdk_logger.propagate = False
    logging.getLogger("aiohttp").setLevel(logging.WARNING)


def split_command(text: str) -> tuple[str, str]:
    stripped = text.strip()
    if not stripped:
        return "help", ""
    parts = stripped.split(None, 1)
    route = parts[0].lower()
    title = parts[1].strip() if len(parts) > 1 else ""
    return route, title


def _help_blocks() -> list[dict]:
    return [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": "Productivity Bot help"},
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    "Commands:\n"
                    "- `/pbot` - Show this help.\n"
                    "- `/pbot help` - Show this help.\n"
                    "- `/pbot add [title]` - Add a personal task; omit the title to open a form.\n"
                    "- `/pbot list` - Open your private open-task list.\n"
                    "Message shortcut: **Add to Personal Todo**.\n"
                    "Open the App Home tab for your private dashboard."
                ),
            },
        },
    ]


def _slack_request_id(team: str, user: str, trigger_id: object) -> str | None:
    if not isinstance(trigger_id, str) or not trigger_id.strip():
        return None
    seed = f"{team}:{user}:{trigger_id.strip()}".encode()
    return f"slack:{hashlib.sha256(seed).hexdigest()}"


async def _respond_private(respond, **payload) -> None:
    if respond is None:
        return
    try:
        await respond(**payload)
    except ValueError:
        # A view-originated action may have no response_url; Home is refreshed separately.
        pass


async def _open_add_modal(
    client,
    team: str,
    user: str,
    trigger_id: object,
    title: str,
    respond,
) -> None:
    request_id = _slack_request_id(team, user, trigger_id)
    if client is None or request_id is None or not isinstance(trigger_id, str):
        await _respond_private(
            respond,
            response_type="ephemeral",
            text="Couldn't open the task form. Try again.",
        )
        return
    await client.views_open(
        trigger_id=trigger_id.strip(),
        view=add_modal_view(team, user, request_id, title),
    )


async def _capture_and_confirm(
    db: Database | None,
    team: str,
    user: str,
    title: str,
    trigger_id: object,
    respond,
) -> None:
    request_id = _slack_request_id(team, user, trigger_id)
    if request_id is None:
        await _respond_private(
            respond,
            response_type="ephemeral",
            text="Couldn't save the task. Try again.",
        )
        return
    if db is None:
        await _respond_private(
            respond,
            response_type="ephemeral",
            text="Personal tasks are unavailable right now.",
        )
        return
    account_owner = await owner(db, team, user, create=True)
    try:
        item = await asyncio.to_thread(
            capture,
            db,
            account_owner,
            request_id,
            title,
        )
    except TodoValidationError as exc:
        await _respond_private(respond, response_type="ephemeral", text=str(exc))
        return
    await _respond_private(
        respond,
        response_type="ephemeral",
        text=f"Saved to your personal todos: {escape_slack_text(item.get('title', title))}",
    )


async def _todo_blocks_for(
    db: Database | None,
    account_owner,
    *,
    page: int,
    source: str,
) -> list[dict]:
    if db is None or account_owner is None:
        return todo_blocks([], source=source, page=0, has_more=False)
    rows, current_page, has_more = await asyncio.to_thread(
        open_tasks_page,
        db,
        account_owner,
        page,
    )
    return todo_blocks(
        rows,
        source=source,
        page=current_page,
        has_more=has_more,
    )


async def _refresh_list(
    db: Database | None,
    account_owner,
    page: int,
    respond,
) -> None:
    blocks = await _todo_blocks_for(
        db,
        account_owner,
        page=page,
        source=SOURCE_LIST,
    )
    await _respond_private(
        respond,
        response_type="ephemeral",
        replace_original=True,
        text="Your open personal tasks.",
        blocks=blocks,
    )


def create_app(settings: SlackSettings, db: Database | None = None) -> AsyncApp:
    app = AsyncApp(token=settings.slack_bot_token.get_secret_value())

    # Socket Mode delivers /pbot over the websocket; the manifest URL is a required placeholder.
    @app.command("/pbot")
    async def handle_pbot_command(
        ack,
        command,
        context,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        raw_text = command.get("text", "") if isinstance(command, dict) else ""
        route, title = split_command(raw_text if isinstance(raw_text, str) else "")
        if route == "help":
            await ack(
                response_type="ephemeral",
                text=HELP_TEXT,
                blocks=_help_blocks(),
            )
            return
        if route == "add":
            title = title.strip()
            trigger_id = command.get("trigger_id") if isinstance(command, dict) else None
            if not is_valid_title(title):
                await ack()
                await _open_add_modal(
                    client,
                    team,
                    user,
                    trigger_id,
                    title,
                    respond,
                )
                return
            await ack()
            await _capture_and_confirm(
                db,
                team,
                user,
                title,
                trigger_id,
                respond,
            )
            return
        if route == "list":
            await ack()
            if db is None:
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    text="Personal tasks are unavailable right now.",
                )
                return
            account_owner = await owner(db, team, user, create=False)
            await _refresh_list(db, account_owner, 0, respond)
            return
        # Unknown or not-yet-implemented routes return private help and touch no stored data.
        await ack(
            response_type="ephemeral",
            text=HELP_TEXT,
            blocks=_help_blocks(),
        )

    @app.shortcut(SHORTCUT_ADD_TODO)
    async def handle_add_personal_todo(
        ack,
        shortcut,
        context,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        title = ""
        trigger_id = None
        if isinstance(shortcut, dict):
            trigger_id = shortcut.get("trigger_id")
            message = shortcut.get("message")
            if isinstance(message, dict):
                raw_title = message.get("text", "")
                if isinstance(raw_title, str):
                    title = raw_title.strip()
        if not is_valid_title(title):
            await ack()
            await _open_add_modal(
                client,
                team,
                user,
                trigger_id,
                title,
                respond,
            )
            return
        await ack()
        await _capture_and_confirm(
            db,
            team,
            user,
            title,
            trigger_id,
            respond,
        )

    @app.view(MODAL_ADD_TODO)
    async def handle_add_modal_submit(ack, view, context, client=None) -> None:
        team, user = verified_slack_identity(context)
        raw_metadata = view.get("private_metadata") if isinstance(view, dict) else None
        metadata = parse_modal_metadata(raw_metadata)
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            await ack()
            return
        title = submitted_modal_title(view).strip()
        if not is_valid_title(title):
            await ack(
                response_action="errors",
                errors={TITLE_BLOCK_ID: TITLE_ERROR},
            )
            return
        await ack()
        if db is None:
            return
        account_owner = await owner(db, team, user, create=True)
        try:
            await asyncio.to_thread(
                capture,
                db,
                account_owner,
                metadata["request_id"],
                title,
            )
        except TodoValidationError:
            return
        if client is not None:
            await publish_home(client, db, team, user)

    @app.action(ACTION_COMPLETE_TODO)
    async def handle_complete_todo(
        ack,
        action,
        context,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_complete_action(raw_value)
        if parsed is None:
            if client is not None:
                await publish_home(client, db, team, user)
            return
        todo_id, revision, page, source = parsed
        account_owner = await owner(db, team, user, create=False)
        if account_owner is not None:
            try:
                await asyncio.to_thread(
                    complete_personal,
                    db,
                    account_owner,
                    todo_id,
                    revision,
                )
            except TodoValidationError:
                pass
        if client is not None:
            await publish_home(
                client,
                db,
                team,
                user,
                page=page if source == SOURCE_HOME else 0,
            )
        if source == SOURCE_LIST:
            await _refresh_list(db, account_owner, page, respond)

    @app.action(ACTION_PREV_PAGE)
    @app.action(ACTION_NEXT_PAGE)
    async def handle_page_todos(
        ack,
        action,
        context,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_page_action(raw_value)
        if parsed is None:
            page, source = 0, SOURCE_HOME
        else:
            page, source = parsed
        account_owner = await owner(db, team, user, create=False)
        if source == SOURCE_HOME:
            if client is not None:
                await publish_home(client, db, team, user, page=page)
            return
        await _refresh_list(db, account_owner, page, respond)

    @app.event("app_home_opened")
    async def handle_app_home_opened(context, client) -> None:
        team, user = verified_slack_identity(context)
        if db is not None:
            await publish_home(client, db, team, user)

    return app


async def main() -> None:
    settings = load_settings()
    mongo_client = MongoClient(settings.mongo_uri)
    handler: AsyncSocketModeHandler | None = None
    try:
        # Resolve the shared database early; later handlers reuse this client.
        db = mongo_client.get_default_database(DEFAULT_MONGO_DB)
        await asyncio.to_thread(ensure_mcp_indexes, db)
        app = create_app(settings, db)
        handler = AsyncSocketModeHandler(app, settings.slack_app_token.get_secret_value())
        logger.info("Slack bot starting")
        await handler.start_async()
    except Exception as exc:
        logger.error("Slack socket handler failed category=%s", type(exc).__name__)
        raise RuntimeError("Slack socket handler failed") from None
    finally:
        try:
            if handler is not None:
                await handler.close_async()
        finally:
            mongo_client.close()
        logger.info("Slack bot stopped")


def run() -> None:
    configure_logging()
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Slack bot stopped")
    except SlackConfigError as exc:
        logger.error("%s", exc)
        raise SystemExit(1) from None
    except Exception as exc:
        logger.error("Slack bot failed category=%s", type(exc).__name__)
        raise SystemExit(1) from None


if __name__ == "__main__":
    run()
