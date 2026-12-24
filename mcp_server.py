import argparse
from collections.abc import Callable

from fastmcp import FastMCP
from pydantic import ValidationError
from pymongo import MongoClient
from pymongo.database import Database
from pymongo.errors import PyMongoError

from config.mcp_env import McpSettings
from mcp_tools.todo import register_todo_tools


def create_server(db: Database, current_user_id: Callable[[], int]) -> FastMCP:
    mcp = FastMCP("Productivity Bot", mask_error_details=True, strict_input_validation=True)
    register_todo_tools(mcp, db, current_user_id)
    return mcp


if __name__ == "__main__":
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--local", action="store_true", required=True, help="Run on loopback only")
    parser.parse_args()

    try:
        settings = McpSettings()
    except ValidationError as exc:
        parser.error(str(exc))

    user_id = settings.mcp_discord_user_id
    if user_id is None:
        parser.error("--local requires MCP_DISCORD_USER_ID")

    try:
        with MongoClient(settings.mongo_uri) as client:
            server = create_server(client[settings.mongo_db], lambda: user_id)
            server.run(transport="http", host="127.0.0.1", port=8000, path="/mcp")
    except PyMongoError:
        parser.error("Cannot initialize MongoDB. Check MONGO_URI and MONGO_DB.")
    except KeyboardInterrupt:
        pass
