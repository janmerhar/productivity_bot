import argparse
import asyncio
from collections.abc import Callable, Sequence
from contextlib import asynccontextmanager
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
from mcp_tools.habits import register_habit_tools
from mcp_tools.pomodoro import register_pomodoro_tools
from mcp_tools.reminders import run_worker
from mcp_tools.settings import register_settings_tools
from mcp_tools.standalone_reminders import register_reminder_tools
from mcp_tools.todo import register_todo_tools
from services.todo_service import ensure_mcp_indexes


SERVER_VERSION = "0.1.0"
SERVER_DESCRIPTION = (
    "Private task management for personal todo lists, reminders, habits, Pomodoro timers, and settings."
)
SERVER_INSTRUCTIONS = (
    "Use these tools only for the signed-in user's private tasks, lists, reminders, habits, timers, and settings. "
    "Dates and times are returned in UTC unless an input takes a timezone or cron expression. "
    "Generate a fresh request_id for each intended creation and reuse it only for identical retries. "
    "Use get_settings and set_timezone to read or update the signed-in user's saved IANA timezone. "
    "For linked Discord accounts, todo reminders use Discord DMs unless todo.due monitoring is active in this chat "
    "or reminder_delivery is chatgpt, and personal reminders use Discord DMs; unlinked accounts require event "
    "monitoring. When a tool result includes notification_note, relay it to the user. "
    "Personal habits are shared for linked Discord accounts, "
    "and daily habit reminders use Discord DMs. Personal Pomodoro timers are shared for linked Discord "
    "accounts, with completion and auto-cycle notifications delivered by Discord DM; otherwise monitor "
    "pomodoro.completed for completion events. "
    "Before permanent deletion or clearing a list, show the affected items and ask for explicit "
    "confirmation; pass the current revision and confirm=true only after the user agrees. "
    "A tool error about missing monitoring means nothing was created or changed. Tell the user plainly "
    "that notifications are not active in this chat, name the event to monitor (todo.due, reminder.due, or "
    "pomodoro.completed), and offer to enable monitoring. If the user agrees and this client lets you "
    "subscribe to events in this conversation, subscribe to that event and retry the tool. Otherwise, ask "
    "the user to say the monitoring request from the error. Never claim a reminder or timer was created or "
    "will notify them after that error."
)


def register_tools(
    mcp: FastMCP, db: Database, current_identity: Callable[[], Identity], *, discord_db: Database,
) -> None:
    register_todo_tools(mcp, db, current_identity, discord_db=discord_db)
    register_reminder_tools(mcp, db, current_identity, discord_db=discord_db)
    register_habit_tools(mcp, db, current_identity, discord_db=discord_db)
    register_pomodoro_tools(mcp, db, current_identity, discord_db=discord_db)
    register_settings_tools(mcp, db, current_identity, discord_db=discord_db)


def _worker_lifespan(db: Database, discord_db: Database):
    @asynccontextmanager
    async def lifespan(server):
        stop = Event()
        worker = asyncio.create_task(asyncio.to_thread(run_worker, db, stop, discord_db=discord_db))
        try:
            yield {}
        finally:
            stop.set()
            await worker

    return lifespan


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

    webhook_key = WebhookSettings().mcp_webhook_key
    events_enabled = webhook_key is not None
    mcp = FastMCP(
        "Productivity Tasks",
        version=SERVER_VERSION,
        description=SERVER_DESCRIPTION,
        instructions=SERVER_INSTRUCTIONS,
        auth=auth,
        mask_error_details=True,
        strict_input_validation=True,
        lifespan=_worker_lifespan(db, discord_db) if events_enabled else None,
    )
    register_tools(mcp, db, current_identity, discord_db=discord_db)
    if events_enabled:
        register_events(mcp, db, current_identity, webhook_key=webhook_key)
    return mcp


def serve(settings: RemoteMcpSettings, auth: AuthProvider) -> None:
    with MongoClient(settings.mongo_uri.get_secret_value()) as client:
        db = client.get_default_database(DEFAULT_MONGO_DB)
        ensure_mcp_indexes(db)
        create_server(db, auth=auth).run(
            transport="http",
            host="127.0.0.1",
            port=8000,
            path="/mcp",
            stateless_http=True,
            allowed_hosts=[settings.mcp_base_url.host],
            uvicorn_config={"access_log": True, "log_level": "info"},
        )


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.parse_args(argv)

    try:
        settings = RemoteMcpSettings()
        auth = TodoAuthProvider(settings)
    except ValidationError as exc:
        parser.error(str(exc))

    try:
        serve(settings, auth)
    except PyMongoError:
        parser.error("Cannot initialize MongoDB. Check MONGO_URI, network access and credentials.")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
