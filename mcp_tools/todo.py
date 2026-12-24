import asyncio
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Annotated, Literal, TypedDict

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field
from pymongo.database import Database
from pymongo.errors import PyMongoError

from services.todo_service import get_personal, list_personal


class Todo(TypedDict):
    id: str
    title: str
    description: str | None
    status: str
    list_name: str
    due_at: str | None


class TodoPage(TypedDict):
    items: list[Todo]
    has_more: bool


def _due_at(value: datetime | str | None) -> str | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    # PyMongo returns naive UTC datetimes by default.
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _todo(item: dict, parent: dict) -> Todo:
    return {
        "id": str(item["_id"]),
        "title": item["title"],
        "description": item.get("body") or None,
        "status": item.get("status") or "todo",
        "list_name": parent["name"],
        "due_at": _due_at(item.get("due_at")),
    }


def register_todo_tools(mcp: FastMCP, db: Database, current_user_id: Callable[[], int]) -> None:
    @mcp.tool(annotations={"readOnlyHint": True})
    async def list_todos(
        status: Literal["open", "done", "all"] = "open",
        limit: Annotated[int, Field(ge=1, le=50)] = 50,
    ) -> TodoPage:
        """List personal Todos newest first. Open includes both to-do and in-progress items."""
        try:
            rows = await asyncio.to_thread(
                list_personal,
                db,
                current_user_id(),
                sort="descending",
                status=status,
                limit=limit + 1,
            )
        except PyMongoError:
            raise ToolError("Todo database unavailable.") from None
        return {
            "items": [_todo(item, parent) for item, parent in rows[:limit]],
            "has_more": len(rows) > limit,
        }

    @mcp.tool(annotations={"readOnlyHint": True})
    async def get_todo(todo_id: str) -> Todo:
        """Get a personal Todo, including a completed one, by its ID from list_todos."""
        try:
            row = await asyncio.to_thread(get_personal, db, current_user_id(), todo_id)
        except PyMongoError:
            raise ToolError("Todo database unavailable.") from None
        if row is None:
            raise ToolError("Todo not found.")
        return _todo(*row)
