from __future__ import annotations

import asyncio
import logging

from pymongo import MongoClient
from pymongo.database import Database
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp

from config.mongo_env import DEFAULT_MONGO_DB
from config.slack_env import SlackConfigError, SlackSettings, load_settings
from slack_bot.identity import owner, verified_slack_identity

logger = logging.getLogger(__name__)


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


def create_app(settings: SlackSettings, db: Database | None = None) -> AsyncApp:
    app = AsyncApp(token=settings.slack_bot_token.get_secret_value())

    @app.event("app_home_opened")
    async def handle_app_home_opened(context) -> None:
        team, user = verified_slack_identity(context)
        if db is not None:
            await owner(db, team, user, create=False)
        # Home rendering is implemented in a follow-up ticket.
        return None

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
