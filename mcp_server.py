import argparse
import asyncio
from collections.abc import Callable
from contextlib import ExitStack, asynccontextmanager
from threading import Event

from fastmcp import FastMCP
from fastmcp.server.auth import AuthProvider
from pydantic import ValidationError
from pymongo import MongoClient
from pymongo.database import Database
from pymongo.errors import PyMongoError

from config.mcp_env import RemoteMcpSettings, WebhookSettings
from config.mongo_env import DEFAULT_MONGO_DB
from mcp_tools.auth import Identity, TodoAuthProvider, auth0_identity
from mcp_tools.events import register_events
from mcp_tools.pomodoro import register_pomodoro_tools
from mcp_tools.reminders import run_worker
from mcp_tools.standalone_reminders import register_reminder_tools
from mcp_tools.todo import register_todo_tools
from services.todo_service import ensure_mcp_indexes


def create_server(
    db: Database,
    current_identity: Callable[[], Identity] | None = None,
    *,
    auth: AuthProvider,
    discord_db: Database | None = None,
) -> FastMCP:
    if auth is None:
        raise ValueError("OAuth authentication is required for MCP access.")
    if current_identity is None:
        current_identity = auth0_identity
    if discord_db is None:
        discord_db = db

    @asynccontextmanager
    async def lifespan(server):
        stop = Event()
        worker = asyncio.create_task(asyncio.to_thread(run_worker, db, stop, discord_db=discord_db))
        try:
            yield {}
        finally:
            stop.set()
            await worker

    events_enabled = WebhookSettings().mcp_webhook_key is not None
    mcp = FastMCP(
        "Productivity Tasks", auth=auth, mask_error_details=True, strict_input_validation=True,
        lifespan=lifespan if events_enabled else None,
    )
    register_todo_tools(mcp, db, current_identity, discord_db=discord_db)
    register_reminder_tools(mcp, db, current_identity, discord_db=discord_db)
    register_pomodoro_tools(mcp, db, current_identity, discord_db=discord_db)
    if events_enabled:
        register_events(mcp, db, current_identity)
    return mcp


if __name__ == "__main__":
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.parse_args()

    try:
        settings = RemoteMcpSettings()
        auth = TodoAuthProvider(settings)
    except ValidationError as exc:
        parser.error(str(exc))

    try:
        with ExitStack() as stack:
            client = stack.enter_context(MongoClient(settings.mongo_uri.get_secret_value()))
            db = client.get_default_database(DEFAULT_MONGO_DB)
            ensure_mcp_indexes(db)
            server = create_server(db, auth=auth)
            server.run(
                transport="http",
                host="127.0.0.1",
                port=8000,
                path="/mcp",
                stateless_http=True,
                allowed_hosts=[settings.mcp_base_url.host],
                uvicorn_config={"access_log": False},
            )
    except PyMongoError:
        parser.error("Cannot initialize MongoDB. Check MONGO_URI, network access and credentials.")
    except KeyboardInterrupt:
        pass
