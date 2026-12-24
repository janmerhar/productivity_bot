import argparse
import asyncio
from collections.abc import Callable
from contextlib import ExitStack, asynccontextmanager
from functools import partial
from threading import Event

from fastmcp import FastMCP
from fastmcp.server.auth import AuthProvider
from pydantic import ValidationError
from pymongo import MongoClient
from pymongo.database import Database
from pymongo.errors import PyMongoError

from config.mcp_env import DEVELOPMENT_USER_ID, LocalMcpSettings, RemoteMcpSettings, WebhookSettings
from mcp_tools.auth import Identity, TodoAuthProvider, auth0_identity
from mcp_tools.events import register_events
from mcp_tools.pomodoro import register_pomodoro_tools
from mcp_tools.reminders import run_worker
from mcp_tools.standalone_reminders import register_reminder_tools
from mcp_tools.todo import register_todo_tools
from services.todo_service import ensure_mcp_indexes


def local_identity(user_id: str = DEVELOPMENT_USER_ID) -> Identity:
    return Identity("local", user_id, can_write=True)


def create_server(
    db: Database,
    current_identity: Callable[[], Identity] | None = None,
    *,
    auth: AuthProvider | None = None,
    discord_db: Database | None = None,
) -> FastMCP:
    if current_identity is None:
        current_identity = auth0_identity if auth is not None else local_identity

    @asynccontextmanager
    async def lifespan(server):
        stop = Event()
        worker = asyncio.create_task(asyncio.to_thread(run_worker, db, stop, discord_db=discord_db))
        try:
            yield {}
        finally:
            stop.set()
            await worker

    events_enabled = auth is not None and WebhookSettings().mcp_webhook_key is not None
    mcp = FastMCP(
        "Productivity Tasks", auth=auth, mask_error_details=True, strict_input_validation=True,
        lifespan=lifespan if events_enabled else None,
    )
    register_todo_tools(mcp, db, current_identity, discord_db=discord_db)
    register_reminder_tools(mcp, db, current_identity)
    register_pomodoro_tools(mcp, db, current_identity, remote=auth is not None)
    if events_enabled:
        register_events(mcp, db, current_identity)
    return mcp


if __name__ == "__main__":
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument(
        "--local", action="store_true", help="Force local mode even when Auth0 is configured"
    )
    args = parser.parse_args()

    try:
        settings = LocalMcpSettings()
        if args.local or not (settings.mcp_base_url or settings.mcp_auth0_issuer):
            current_identity = partial(local_identity, settings.mcp_local_user_id)
            auth = None
            allowed_hosts = ["127.0.0.1", "localhost"]
        else:
            settings = RemoteMcpSettings()
            current_identity = partial(
                auth0_identity,
                discord_claim=str(settings.mcp_base_url).rstrip("/") + "/discord_user_id",
                discord_client_id=settings.mcp_discord_client_id,
            )
            auth = TodoAuthProvider(settings)
            allowed_hosts = [settings.mcp_base_url.host]
    except ValidationError as exc:
        parser.error(str(exc))

    try:
        with ExitStack() as stack:
            client = stack.enter_context(MongoClient(settings.mcp_mongo_uri.get_secret_value()))
            db = client[settings.mongo_db]
            ensure_mcp_indexes(db)
            discord_db = None
            if isinstance(settings, RemoteMcpSettings) and settings.mcp_discord_mongo_uri is not None:
                discord_client = stack.enter_context(MongoClient(settings.mcp_discord_mongo_uri.get_secret_value()))
                discord_db = discord_client[settings.mcp_discord_mongo_db]
            server = create_server(db, current_identity, auth=auth, discord_db=discord_db)
            server.run(
                transport="http",
                host="127.0.0.1",
                port=8000,
                path="/mcp",
                stateless_http=True,
                allowed_hosts=allowed_hosts,
                uvicorn_config={"access_log": False},
            )
    except PyMongoError:
        parser.error("Cannot initialize MongoDB. Check MONGO_URI, MONGO_DB, and any MCP connection settings.")
    except KeyboardInterrupt:
        pass
