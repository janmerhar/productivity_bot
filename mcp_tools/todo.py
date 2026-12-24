from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Annotated, Literal, TypedDict

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field
from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import PyMongoError

from mcp_tools.auth import Identity
from services.todo_service import (
    TodoValidationError,
    _unchanged_item,
    account_id,
    create_personal,
    delete_personal,
    get_personal,
    list_personal,
    update_personal,
)


class Todo(TypedDict):
    id: str
    revision: int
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
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def _todo(item: dict, parent: dict) -> Todo:
    return {
        "id": str(item["_id"]),
        "revision": item.get("revision", 0),
        "title": item["title"],
        "description": item.get("body") or None,
        "status": item.get("status") or "todo",
        "list_name": parent["name"],
        "due_at": _due_at(item.get("due_at")),
    }


READ = {"readOnlyHint": True, "openWorldHint": False, "destructiveHint": False}
CREATE = {"readOnlyHint": False, "openWorldHint": False, "destructiveHint": False}
MODIFY = {"readOnlyHint": False, "openWorldHint": False, "destructiveHint": True}
Title = Annotated[str, Field(min_length=1, max_length=100)]
Description = Annotated[str, Field(max_length=800)]


def _parse_due(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        due = datetime.fromisoformat(value)
        if due.tzinfo is not None:
            return due.astimezone(UTC)
    except (ValueError, OverflowError):
        pass
    raise ToolError("Use an ISO 8601 date and time with a UTC offset or Z.")


def register_todo_tools(
    mcp: FastMCP, db: Database, current_identity: Callable[[], Identity]
) -> None:
    @contextmanager
    def account(*, write: bool = False, create: bool = False):
        identity = current_identity()
        if write and not identity.can_write:
            raise ToolError("Task write access required.")
        try:
            user_id = account_id(db, identity.issuer, identity.subject, create=create)
            if user_id is None and write:
                raise ToolError("Todo not found.")
            yield user_id
        except PyMongoError:
            raise ToolError("Todo database unavailable.") from None
        except TodoValidationError as exc:
            raise ToolError(str(exc)) from None

    @mcp.tool(annotations=READ)
    def list_todos(
        status: Literal["open", "done", "all"] = "open",
        limit: Annotated[int, Field(ge=1, le=50)] = 50,
        offset: Annotated[int, Field(ge=0, le=2147483647)] = 0,
    ) -> TodoPage:
        """List personal tasks newest first. Open includes to-do and in-progress tasks.
        If has_more is true, add the number returned to offset for the next page.
        """
        with account() as user_id:
            if user_id is None:
                return {"items": [], "has_more": False}
            rows = list_personal(
                db, user_id, sort="descending", status=status, limit=limit + 1, offset=offset
            )
        return {
            "items": [_todo(item, parent) for item, parent in rows[:limit]],
            "has_more": len(rows) > limit,
        }

    @mcp.tool(annotations=READ)
    def get_todo(todo_id: str) -> Todo:
        """Get a personal task by ID, including completed tasks."""
        with account() as user_id:
            row = get_personal(db, user_id, todo_id) if user_id is not None else None
        if row is None:
            raise ToolError("Todo not found.")
        return _todo(*row)

    @mcp.tool(annotations=CREATE)
    def create_todo(
        title: Title,
        request_id: Annotated[str, Field(min_length=1, max_length=64, pattern=r"^\S+$")],
        description: Description | None = None,
        due_at: str | None = None,
    ) -> Todo:
        """Create a personal task. Generate a fresh UUID request_id per task and reuse it only
        for retries. Title and description combined allow 800 characters. Use ISO 8601 with
        timezone for due_at. Due dates do not send reminders.
        """
        due = _parse_due(due_at)
        with account(write=True, create=True) as user_id:
            row = create_personal(
                db, user_id, request_id, title.strip(), (description or "").strip() or None, due
            )
        return _todo(*row)

    def update(todo_id: str, changes: dict) -> Todo:
        with account(write=True) as user_id:
            row = update_personal(db, user_id, todo_id, changes)
        if row is None:
            raise ToolError("Todo not found.")
        return _todo(*row)

    @mcp.tool(annotations=MODIFY)
    def update_todo(
        todo_id: str,
        title: Title | None = None,
        description: Description | None = None,
        due_at: str | None = None,
    ) -> Todo:
        """Edit a personal task. Omit unchanged fields. Use an empty string to clear a
        description or due date. Use ISO 8601 with timezone for a new due date.
        """
        changes = {}
        if title is not None:
            changes["title"] = title.strip()
        if description is not None:
            changes["body"] = description.strip() or None
        if due_at is not None:
            changes["due_at"] = _parse_due(due_at)
        return update(todo_id, changes)

    @mcp.tool(annotations=MODIFY)
    def set_todo_status(todo_id: str, status: Literal["todo", "in_progress", "done"]) -> Todo:
        """Set a personal task's status. Use todo or in_progress to reopen a completed task."""
        with account(write=True) as user_id:
            row = get_personal(db, user_id, todo_id)
            if row is None:
                raise ToolError("Todo not found.")
            item, parent = row
            if (item.get("status") or "todo") == status:
                return _todo(item, parent)

            now = datetime.now(UTC)
            changes = {
                "status": status,
                "updated_at": now,
                "completed_at": now if status == "done" else None,
            }
            updated = db.todos.find_one_and_update(
                _unchanged_item(item, parent),
                {"$set": changes, "$inc": {"revision": 1}},
                return_document=ReturnDocument.AFTER,
            )
            if updated is None:
                raise ToolError("Task changed. Refresh and retry.")
            return _todo(updated, parent)

    @mcp.tool(annotations=MODIFY)
    def complete_todo(todo_id: str) -> Todo:
        """Mark one personal task as done. Repeating this leaves it completed."""
        return set_todo_status(todo_id, "done")

    @mcp.tool(annotations=MODIFY)
    def delete_todo(
        todo_id: str, revision: Annotated[int, Field(ge=0)], confirm: bool = False
    ) -> dict[str, str]:
        """Permanently delete one task. Ask the user to confirm the specific task first.
        Supply the revision shown and set confirm to true only after explicit confirmation.
        If the task has changed, show it again and ask for fresh confirmation.
        """
        if not confirm:
            raise ToolError("Confirm permanent deletion of this specific task first.")
        with account(write=True) as user_id:
            if not delete_personal(db, user_id, todo_id, revision):
                raise ToolError("Todo not found.")
        return {"deleted_id": todo_id}
