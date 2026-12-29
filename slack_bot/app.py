from __future__ import annotations

import asyncio
import logging

from pymongo import MongoClient
from pymongo.database import Database
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp

from config.mongo_env import DEFAULT_MONGO_DB
from config.slack_env import SlackConfigError, SlackSettings, load_settings
from slack_bot.home import publish_home
from slack_bot.identity import verified_slack_identity

logger = logging.getLogger(__name__)

HELP_TEXT = (
    "Productivity Bot help: /pbot or /pbot help. "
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
                    "• `/pbot` — Show this help.\n"
                    "• `/pbot help` — Show this help.\n"
                    "Open the App Home tab for your private dashboard."
                ),
            },
        },
    ]


def create_app(settings: SlackSettings, db: Database | None = None) -> AsyncApp:
    app = AsyncApp(token=settings.slack_bot_token.get_secret_value())

    # Socket Mode delivers /pbot over the websocket; the manifest URL is a required placeholder.
    @app.command("/pbot")
    async def handle_pbot_command(ack, command, context) -> None:
        verified_slack_identity(context)
        raw_text = command.get("text", "") if isinstance(command, dict) else ""
        route, _ = split_command(raw_text if isinstance(raw_text, str) else "")
        if route == "help":
            await ack(
                response_type="ephemeral",
                text=HELP_TEXT,
                blocks=_help_blocks(),
            )
            return
        # Unknown or not-yet-implemented routes return private help and touch no stored data.
        await ack(
            response_type="ephemeral",
            text=HELP_TEXT,
            blocks=_help_blocks(),
        )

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
