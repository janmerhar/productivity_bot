from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from threading import Lock
from typing import Annotated, Literal, TypedDict

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field
from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from mcp_tools.account import todo_account
from mcp_tools.auth import Identity
from mcp_tools.common import (
    CREATE,
    DESTRUCTIVE,
    Confirm,
    Description,
    Limit,
    ListId,
    ListRevision,
    Offset,
    OptionalDescription,
    OptionalListId,
    OptionalTitle,
    READ,
    RequestId,
    Revision,
    Title,
    TodoId,
    UPDATE,
)
from mcp_tools.reminders import (
    MONITOR_FIRST,
    reminder_changes,
    reminder_time,
    schedule_reminder,
)
from mcp_tools.time_utils import parse_time, stored_time
from mcp_tools.todo_lists import (
    TodoList,
    TodoListPage,
    browse_lists,
    owned_list,
    remove_list_items,
    save_list,
)
from services.todo_service import (
    _unchanged_item,
    create_in_list,
    default_personal_list,
    delete_personal,
    ensure_shared_indexes,
    get_personal,
    guarded_item_update,
    list_items,
    list_personal,
    update_personal,
)


class Todo(TypedDict):
    id: str
    revision: int
    title: str
    description: str | None
    status: str
    list_id: str
    list_name: str
    due_at: str | None
    remind_at: str | None
    remind_before_minutes: int | None


class TodoPage(TypedDict):
    items: list[Todo]
    has_more: bool


class ClearedTodoList(TypedDict):
    list_id: str
    removed_count: int


class DeletedTodoList(TypedDict):
    deleted_id: str
    removed_count: int


class DeletedTodo(TypedDict):
    deleted_id: str


def _todo(item: dict, parent: dict) -> Todo:
    due = stored_time(item.get("due_at"))
    reminder = item.get("reminder") or {}
    remind_at = stored_time(item.get("remind_at"))
    return {
        "id": str(item["_id"]),
        "revision": item.get("revision", 0),
        "title": item["title"],
        "description": item.get("body") or None,
        "status": item.get("status") or "todo",
        "list_id": str(parent["_id"]),
        "list_name": parent["name"],
        "due_at": due.isoformat() if due else None,
        "remind_at": remind_at.isoformat() if remind_at else None,
        "remind_before_minutes": reminder.get("remind_before_minutes"),
    }


ListName = Annotated[
    str, Field(description="Personal list name, 1 to 80 characters and unique ignoring case."),
]
_REMIND_BEFORE_DESCRIPTION = "Whole minutes before due_at to remind; 0 reminds at the deadline."
RemindBeforeMinutes = Annotated[
    int,
    Field(ge=0, strict=True, description=_REMIND_BEFORE_DESCRIPTION),
]
OptionalRemindBeforeMinutes = Annotated[
    RemindBeforeMinutes | None, Field(description=_REMIND_BEFORE_DESCRIPTION),
]
_DUE_AT_DESCRIPTION = "Offset-aware ISO 8601 due timestamp; use an empty string on update to clear."
DueAt = Annotated[
    str,
    Field(description=_DUE_AT_DESCRIPTION),
]
OptionalDueAt = Annotated[DueAt | None, Field(description=_DUE_AT_DESCRIPTION)]
_REMIND_AT_DESCRIPTION = "Offset-aware ISO 8601 reminder timestamp; use an empty string on update to clear."
RemindAt = Annotated[
    str,
    Field(description=_REMIND_AT_DESCRIPTION),
]
OptionalRemindAt = Annotated[RemindAt | None, Field(description=_REMIND_AT_DESCRIPTION)]
TodoStatusFilter = Annotated[
    Literal["open", "done", "all"],
    Field(description="Filter: open covers todo and in_progress, done covers completed, or all."),
]
TodoStatus = Annotated[
    Literal["todo", "in_progress", "done"],
    Field(description="New status; todo or in_progress reopens a completed task."),
]


def register_todo_tools(
    mcp: FastMCP, mcp_db: Database, current_identity: Callable[[], Identity], *, discord_db: Database | None = None,
) -> None:
    # shortcut: serialize moves and list deletion in this server, use transactions for multiple workers.
    list_move_lock = Lock()

    @contextmanager
    def account(
        *, write: bool = False, create: bool = False, for_list: bool = False, scheduling: bool = False
    ):
        with todo_account(current_identity, mcp_db, discord_db, write=write, create=create) as resolved:
            yield _prepare_account(resolved, write=write, for_list=for_list, scheduling=scheduling)

    def _prepare_account(resolved, *, write: bool, for_list: bool, scheduling: bool):
        task_db, user_id, internal = resolved
        if user_id is None and scheduling:
            raise ToolError(MONITOR_FIRST)
        if user_id is None and (write or for_list):
            raise ToolError("List not found." if for_list else "Todo not found.")
        if write and isinstance(user_id, int):
            ensure_shared_indexes(task_db)
        return resolved

    @mcp.tool(title="Browse Todo Lists", annotations=READ)
    def browse_todo_lists(limit: Limit = 50, offset: Offset = 0) -> TodoListPage:
        """Browse personal lists with IDs, revisions and counts including completed tasks.
        Personal comes first, then custom lists by name. Increase offset to page through results.
        """
        with account() as (db, user_id, internal):
            if user_id is None:
                return {"items": [], "has_more": False}
            return browse_lists(db, user_id, limit, offset)

    @mcp.tool(title="Create Todo List", annotations=CREATE)
    def create_todo_list(name: ListName) -> TodoList:
        """Create a custom personal list with a unique name of 1 to 80 characters."""
        with account(write=True, create=True) as (db, user_id, internal):
            return save_list(db, user_id, name)

    @mcp.tool(title="Rename Todo List", annotations=UPDATE)
    def edit_todo_list(list_id: ListId, name: ListName) -> TodoList:
        """Rename a custom personal list. Use a unique name of 1 to 80 characters."""
        with account(write=True, for_list=True) as (db, user_id, internal):
            return save_list(db, user_id, name, list_id)

    @mcp.tool(title="Clear Todo List", annotations=DESTRUCTIVE)
    def clear_todo_list(
        list_id: ListId, revision: ListRevision, confirm: Confirm = False
    ) -> ClearedTodoList:
        """Permanently remove all tasks, including completed tasks, but keep the list.
        Show the list name and task count from browse_todo_lists. Only after explicit user
        confirmation, pass that revision and confirm=true. Confirm again if it has changed.
        """
        with account(write=True, for_list=True) as (db, user_id, internal):
            count = remove_list_items(db, user_id, list_id, revision, confirm, delete=False)
        return {"list_id": list_id, "removed_count": count}

    @mcp.tool(title="Delete Todo List", annotations=DESTRUCTIVE)
    def delete_todo_list(
        list_id: ListId, revision: ListRevision, confirm: Confirm = False
    ) -> DeletedTodoList:
        """Permanently delete a custom list and all its tasks, including completed tasks.
        Show the list name and task count from browse_todo_lists. Only after explicit user
        confirmation, pass that revision and confirm=true. Confirm again if it has changed.
        """
        with account(write=True, for_list=True) as (db, user_id, internal), list_move_lock:
            count = remove_list_items(db, user_id, list_id, revision, confirm, delete=True)
        return {"deleted_id": list_id, "removed_count": count}

    @mcp.tool(title="List Todos", annotations=READ)
    def list_todos(
        status: TodoStatusFilter = "open",
        limit: Limit = 50,
        offset: Offset = 0,
        list_id: OptionalListId = None,
    ) -> TodoPage:
        """List personal tasks newest first. Open includes to-do and in-progress tasks.
        Optionally filter by list_id from browse_todo_lists. If has_more is true, add the
        number returned to offset for the next page.
        """
        with account(for_list=list_id is not None) as (db, user_id, internal):
            if user_id is None:
                return {"items": [], "has_more": False}
            filters = {"sort": "descending", "status": status, "limit": limit + 1, "offset": offset}
            if list_id is None:
                rows = list_personal(db, user_id, **filters)
            else:
                parent = owned_list(db, user_id, list_id)
                rows = list_items(db, {parent["_id"]: parent}, **filters)
        return {
            "items": [_todo(item, parent) for item, parent in rows[:limit]],
            "has_more": len(rows) > limit,
        }

    @mcp.tool(title="Get Todo", annotations=READ)
    def get_todo(todo_id: TodoId) -> Todo:
        """Get a personal task by ID, including completed tasks."""
        with account() as (db, user_id, internal):
            row = get_personal(db, user_id, todo_id) if user_id is not None else None
        if row is None:
            raise ToolError("Todo not found.")
        return _todo(*row)

    @mcp.tool(title="Create Todo", annotations=CREATE)
    def create_todo(
        title: Title,
        request_id: RequestId,
        description: OptionalDescription = None,
        due_at: OptionalDueAt = None,
        list_id: OptionalListId = None,
        remind_before_minutes: OptionalRemindBeforeMinutes = None,
        remind_at: OptionalRemindAt = None,
    ) -> Todo:
        """Create a personal task. Generate a fresh UUID request_id per task and reuse it only
        for retries. Title and description combined allow 800 characters. Use ISO 8601 with
        timezone for due_at. Omit list_id for Personal or use a list ID from browse_todo_lists.
        Due dates are silent. Only on request, schedule one reminder with remind_before_minutes
        (0 means at the deadline) or a timezone-aware remind_at. Monitoring must be active.
        """
        due = parse_time(due_at) if due_at else None
        scheduling = remind_before_minutes is not None or remind_at is not None
        title = title.strip()
        body = (description or "").strip() or None
        with account(
            write=True, create=list_id is None and not scheduling,
            for_list=list_id is not None, scheduling=scheduling,
        ) as (db, user_id, internal):
            parent = owned_list(db, user_id, list_id) if list_id is not None else None
            alert = reminder = None
            if scheduling:
                alert = reminder_time(due, remind_before_minutes, remind_at)
                if parent is None:
                    parent = default_personal_list(db, user_id, create=False)
                # A retry can arrive after delivery or after monitoring has expired.
                if parent:
                    existing = db.todos.find_one({
                        "list_id": {"$eq": parent["_id"], "$not": {"$type": "array"}},
                        "request_id": request_id,
                        "title": title, "body": body, "due_at": due, "remind_at": alert,
                        "reminder.remind_before_minutes": remind_before_minutes,
                    })
                    if existing:
                        return _todo(existing, parent)
                reminder = schedule_reminder(mcp_db, internal, alert, due, remind_before_minutes)
                if isinstance(user_id, int):
                    reminder.update(account_id=internal, discord_user_id=user_id)
            if parent is None:
                parent = default_personal_list(db, user_id)
            item, parent = create_in_list(
                db, parent, request_id, title, body, due, remind_at=alert, reminder=reminder,
            )
            if parent.get("list_type") == "custom":
                # A concurrent list deletion must see this insert or lose its conditional delete.
                result = db.todo_lists.update_one(
                    {"_id": parent["_id"], "user_id": user_id, "scope": "personal"},
                    {"$inc": {"task_generation": 1}},
                )
                if not result.matched_count:
                    db.todos.delete_one(_unchanged_item(item, parent))
                    raise ToolError("List no longer exists.")
        return _todo(item, parent)

    @mcp.tool(title="Update Todo", annotations=UPDATE)
    def update_todo(
        todo_id: TodoId,
        title: OptionalTitle = None,
        description: OptionalDescription = None,
        due_at: OptionalDueAt = None,
        list_id: OptionalListId = None,
        remind_before_minutes: OptionalRemindBeforeMinutes = None,
        remind_at: OptionalRemindAt = None,
    ) -> Todo:
        """Edit a personal task. To move it, pass the destination list_id from browse_todo_lists.
        Omit unchanged fields. Use an empty string to clear a description or due date.
        Use ISO 8601 with timezone for due_at and remind_at. With monitoring active, set
        remind_before_minutes (0 means at the deadline) or remind_at. Clear either with remind_at="".
        """
        changes = {}
        if title is not None:
            changes["title"] = title.strip()
        if description is not None:
            changes["body"] = description.strip() or None
        if due_at is not None:
            changes["due_at"] = parse_time(due_at) if due_at else None
        with (
            account(write=True) as (db, user_id, internal),
            list_move_lock if list_id is not None else nullcontext(),
        ):
            destination = owned_list(db, user_id, list_id) if list_id is not None else None
            revision = None
            reminder_state = None
            if due_at is not None or remind_before_minutes is not None or remind_at is not None:
                row = get_personal(db, user_id, todo_id)
                if row is None:
                    raise ToolError("Todo not found.")
                item, parent = row
                revision = item.get("revision", 0)
                due = changes.get("due_at", stored_time(item.get("due_at")))
                changes.update(reminder_changes(mcp_db, internal, item, due, remind_before_minutes, remind_at))
                if isinstance(user_id, int) and changes.get("reminder"):
                    changes["reminder"].update(account_id=internal, discord_user_id=user_id)
                if changes.get("reminder") and item.get("reminder"):
                    reminder_state = item["reminder"]["state"]
                if not changes and destination is None:
                    return _todo(item, parent)
            try:
                row = update_personal(
                    db, user_id, todo_id, changes, destination=destination,
                    expected_revision=revision, expected_reminder_state=reminder_state,
                )
            except DuplicateKeyError:
                raise ToolError("A task in that list already uses this request_id.") from None
        if row is None:
            raise ToolError("Todo not found.")
        return _todo(*row)

    @mcp.tool(title="Set Todo Status", annotations=UPDATE)
    def set_todo_status(todo_id: TodoId, status: TodoStatus) -> Todo:
        """Set a personal task's status. Use todo or in_progress to reopen a completed task."""
        with account(write=True) as (db, user_id, internal):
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
            if status == "done" and item.get("reminder"):
                changes.update(remind_at=None, reminder=None)
            updated = guarded_item_update(db,
                _unchanged_item(item, parent),
                {"$set": changes, "$inc": {"revision": 1}},
                return_document=ReturnDocument.AFTER,
            )
            if updated is None:
                raise ToolError("Task changed. Refresh and retry.")
            return _todo(updated, parent)

    @mcp.tool(title="Complete Todo", annotations=UPDATE)
    def complete_todo(todo_id: TodoId) -> Todo:
        """Mark one personal task as done. Repeating this leaves it completed."""
        return set_todo_status(todo_id, "done")

    @mcp.tool(title="Delete Todo", annotations=DESTRUCTIVE)
    def delete_todo(
        todo_id: TodoId, revision: Revision, confirm: Confirm = False
    ) -> DeletedTodo:
        """Permanently delete one task. Ask the user to confirm the specific task first.
        Supply the revision shown and set confirm to true only after explicit confirmation.
        If the task has changed, show it again and ask for fresh confirmation.
        """
        if not confirm:
            raise ToolError("Confirm permanent deletion of this specific task first.")
        with account(write=True) as (db, user_id, internal):
            if not delete_personal(db, user_id, todo_id, revision):
                raise ToolError("Todo not found.")
        return {"deleted_id": todo_id}
