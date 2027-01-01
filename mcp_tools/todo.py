from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import Annotated, Literal

from bson import ObjectId
from fastmcp import FastMCP
from fastmcp.apps import AppConfig, UI_MIME_TYPE
from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult
from pydantic import BaseModel, ConfigDict, Field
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
from mcp_tools.reminder_jobs import _stored_local_utc
from mcp_tools.reminders import (
    MONITOR_FIRST,
    discord_dm_reminder,
    reminder_changes,
    reminder_time,
    schedule_reminder,
    validate_reminder,
)
from mcp_tools.settings import saved_timezone
from mcp_tools.time_utils import parse_time, stored_time, utc_now as _now
from mcp_tools.todo_lists import (
    TodoList,
    TodoListPage,
    browse_lists,
    owned_list,
    remove_list_items,
    save_list,
)
from schemas.schedules import OneTimeSchedule2
from schemas.tasks import TodoReminderTaskData
from schemas.todos import (
    ClearedTodoList,
    DeletedTodo,
    DeletedTodoList,
    Todo,
    TodoPage,
)
from services.todo_service import (
    MAX_CAPTURE,
    CompletionFilter,
    DueFilter,
    capture_titles,
    completion_window,
    _unchanged_item,
    create_in_list,
    default_personal_list,
    delete_personal,
    duplicate_personal,
    ensure_shared_indexes,
    get_personal,
    guarded_item_update,
    list_items_page,
    personal_lists,
    update_personal,
)


def _todo(item: dict, parent: dict, *, notification_note: str | None = None) -> Todo:
    due = stored_time(item.get("due_at"))
    completed = stored_time(item.get("completed_at")) if item.get("status") == "done" else None
    reminder = item.get("reminder") or {}
    remind_at = stored_time(item.get("remind_at"))
    delivery = reminder.get("reminder_delivery")
    if delivery == "auto" and reminder.get("subscription_id"):
        delivery = "chatgpt"
    return Todo(
        id=str(item["_id"]),
        revision=item.get("revision", 0),
        title=item["title"],
        description=item.get("body") or None,
        status=item.get("status") or "todo",
        list_id=str(parent["_id"]),
        list_name=parent["name"],
        due_at=due.isoformat() if due else None,
        due_date=item.get("due_date") if isinstance(item.get("due_date"), str) else None,
        completed_at=completed.isoformat() if completed else None,
        remind_at=remind_at.isoformat() if remind_at else None,
        remind_before_minutes=reminder.get("remind_before_minutes"),
        reminder_delivery=delivery,
        notification_note=notification_note,
    )


def _todo_job_time(value: datetime) -> str:
    return value.astimezone().replace(tzinfo=None).isoformat()


def _card_reminders(db: Database, user_id: int | ObjectId | None, rows: list[tuple[dict, dict]]) -> dict:
    reminders = {}
    discord_ids = []
    for item, _ in rows:
        if item.get("status") == "done":
            continue
        key = str(item["_id"])
        state = (item.get("reminder") or {}).get("state")
        when = stored_time(item.get("remind_at"))
        if state == "pending" and when:
            reminders[key] = {"at": when.isoformat(), "delivery": "chatgpt"}
        elif isinstance(user_id, int) and item.get("due_at"):
            discord_ids.append(key)

    # Discord-created tasks keep their schedule only in the job collection.
    if discord_ids:
        jobs = db.tasks.find({
            "type": "todo", "data.task_id": {"$in": discord_ids},
            "data.created_by_user_id": user_id, "last_run": None,
        }, {"data.task_id": 1, "data.reminder_delivery": 1, "schedule.datetime": 1})
        for job in jobs:
            data = job.get("data")
            schedule = job.get("schedule")
            if not isinstance(data, dict) or not isinstance(schedule, dict):
                continue
            when = _stored_local_utc(schedule.get("datetime"))
            if when and data.get("task_id") in discord_ids and data.get("reminder_delivery") != "off":
                reminders[data["task_id"]] = {
                    "at": when.isoformat(), "delivery": data.get("reminder_delivery", "auto"),
                }
    return reminders


def _schedule_discord_dm_job(
    db: Database,
    user_id: int,
    account_id: ObjectId,
    item: dict,
    alert: datetime,
    delivery: str,
) -> None:
    task_id = str(item["_id"])
    data = TodoReminderTaskData(
        task_id=task_id,
        reminder_delivery=delivery,
        created_by_user_id=user_id,
        assignee_id=item.get("assignee_id"),
    ).model_dump(exclude_none=True)
    schedule = OneTimeSchedule2(datetime=_todo_job_time(alert)).model_dump()
    db.tasks.update_one(
        {"type": "todo", "data.task_id": task_id, "last_run": None},
        {"$set": {
            "guild_id": None,
            "channel_id": None,
            "data": data,
            "schedule": schedule,
            "account_id": account_id,
        }},
        upsert=True,
    )


def _delete_discord_dm_jobs(db: Database, todo_ids: list[str]) -> None:
    if todo_ids:
        db.tasks.delete_many({
            "type": "todo", "data.task_id": {"$in": todo_ids}, "last_run": None,
        })


def _discord_reminder_note(delivery: str) -> str:
    if delivery == "dm_me":
        return "Reminder scheduled by Discord DM."
    return (
        "I scheduled a Discord DM because I couldn't verify that ChatGPT todo reminder monitoring is active. "
        "Would you like to enable it in this chat and switch this reminder to ChatGPT?"
    )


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
    Literal["open", "active", "all", "todo", "in_progress", "done"] | None,
    Field(description="Defaults to open (todo and in_progress), or done for completion history."),
]
TodoStatus = Annotated[
    Literal["todo", "in_progress", "done"],
    Field(description="New status; todo or in_progress reopens a completed task."),
]
OptionalRevision = Annotated[Revision | None, Field(description="Current task revision to reject a stale edit.")]
TodoSort = Annotated[
    Literal["ascending", "descending"] | None,
    Field(description="Sort by completion time for history, deadline for due filters, otherwise creation time."),
]
SearchQuery = Annotated[
    str,
    Field(
        max_length=100,
        description="Case-insensitive text filter across title, description and list name.",
    ),
]
OptionalSearchQuery = Annotated[SearchQuery | None, Field(description="Optional search filter.")]
ReminderDelivery = Annotated[
    Literal["auto", "dm_me", "chatgpt", "off"],
    Field(
        description="Use auto for ChatGPT with Discord DM fallback on linked accounts. "
        "Use chatgpt for ChatGPT only (requires todo.due monitoring), dm_me for Discord, or off to disable."
    ),
]
OptionalReminderDelivery = Annotated[
    ReminderDelivery | None, Field(description="Use auto to try ChatGPT first with Discord DM fallback."),
]


class CaptureEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: RequestId
    title: str = Field(description="One task title, 1 to 100 characters.")


class CaptureResult(BaseModel):
    saved: dict[int, Todo]
    failed: dict[int, str]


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
        """Create a new personal task list with a unique name of 1 to 80 characters.
        To add a task to an existing list, use create_todo with its list_id.
        """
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
            linked_ids = [
                str(row["_id"]) for row in db.todos.find(
                    {"list_id": ObjectId(list_id)}, {"_id": 1},
                )
            ] if isinstance(user_id, int) and ObjectId.is_valid(list_id) else []
            count = remove_list_items(db, user_id, list_id, revision, confirm, delete=False)
            _delete_discord_dm_jobs(db, linked_ids)
        return ClearedTodoList(list_id=list_id, removed_count=count)

    @mcp.tool(title="Delete Todo List", annotations=DESTRUCTIVE)
    def delete_todo_list(
        list_id: ListId, revision: ListRevision, confirm: Confirm = False
    ) -> DeletedTodoList:
        """Permanently delete a custom list and all its tasks, including completed tasks.
        Show the list name and task count from browse_todo_lists. Only after explicit user
        confirmation, pass that revision and confirm=true. Confirm again if it has changed.
        """
        with account(write=True, for_list=True) as (db, user_id, internal), list_move_lock:
            linked_ids = [
                str(row["_id"]) for row in db.todos.find(
                    {"list_id": ObjectId(list_id)}, {"_id": 1},
                )
            ] if isinstance(user_id, int) and ObjectId.is_valid(list_id) else []
            count = remove_list_items(db, user_id, list_id, revision, confirm, delete=True)
            _delete_discord_dm_jobs(db, linked_ids)
        return DeletedTodoList(deleted_id=list_id, removed_count=count)

    list_uri = "ui://productivity/tasks-v1.html"

    @mcp.resource(list_uri, mime_type=UI_MIME_TYPE, app=AppConfig(prefers_border=True))
    def task_list_card() -> str:
        """Personal tasks with local dates, reminders, pagination and undo for the last completion."""
        return Path(__file__).with_name("task_list.html").read_text(encoding="utf-8")

    @mcp.tool(
        title="List Todos", annotations=READ, app=AppConfig(resource_uri=list_uri),
        output_schema=TodoPage.model_json_schema(),
    )
    def list_todos(
        status: TodoStatusFilter = None,
        limit: Limit = 50,
        offset: Offset = 0,
        list_id: OptionalListId = None,
        query: OptionalSearchQuery = None,
        sort: TodoSort = None,
        due: Annotated[DueFilter | None, Field(description="Today in the saved timezone, overdue before now, or both.")] = None,
        completed: Annotated[CompletionFilter | None, Field(description="Completed tasks in a local calendar period. Weeks start Monday.")] = None,
    ) -> ToolResult:
        """List personal tasks, open and newest first by default. Open includes to-do and
        in-progress tasks. Filter by status, list_id, or text in title, description or
        list name. Use due="today_or_overdue" for today's agenda including late tasks.
        Due filters show earliest deadlines first and exclude undated tasks.
        Today and Overdue include date-only deadlines for the local calendar day or earlier;
        date-only deadlines have no exact-time alerts.
        Use completed="last_week" for history by completion time, newest first.
        This includes only tasks still done with a recorded completion time.
        Use total for the count across all pages. If
        has_more is true, add the number returned to offset for the next page.
        """
        if completed and (due or status not in (None, "done", "all")):
            raise ToolError("Use completed without a due filter or an open task status.")
        status = "done" if completed else status or "open"
        with account(for_list=list_id is not None) as (db, user_id, internal):
            timezone = saved_timezone(db, user_id, internal)
            if user_id is None:
                parents = {}
            elif list_id is None:
                parents = personal_lists(db, user_id)
            else:
                parent = owned_list(db, user_id, list_id)
                parents = {parent["_id"]: parent}
            if due and timezone is None:
                raise ToolError("Ask for the user's timezone and save it with set_timezone first.")
            now = _now()
            rows, total = list_items_page(
                db, parents, sort=sort or ("ascending" if due else "descending"),
                status=status, query=query, limit=limit, offset=offset,
                due_period=due or None, timezone=timezone, now=now,
                completed_range=completion_window(completed, timezone, now) if completed else None,
            )
            reminders = _card_reminders(db, user_id, rows)
        page = TodoPage(
            items=[_todo(item, parent) for item, parent in rows],
            total=total,
            has_more=offset + len(rows) < total,
        )
        return ToolResult(structured_content=page.model_dump(), meta={
            "canWrite": current_identity().can_write,
            "timezone": timezone or "UTC",
            "reminders": reminders,
            "filters": {
                "status": status, "limit": limit, "offset": offset, "list_id": list_id,
                "query": query, "sort": sort, "due": due, "completed": completed,
            },
        })

    @mcp.tool(title="Get Todo", annotations=READ)
    def get_todo(todo_id: TodoId) -> Todo:
        """Get a personal task by ID, including completed tasks."""
        with account() as (db, user_id, internal):
            row = get_personal(db, user_id, todo_id) if user_id is not None else None
        if row is None:
            raise ToolError("Todo not found.")
        return _todo(*row)

    @mcp.tool(title="Create Task (Todo)", annotations=CREATE)
    def create_todo(
        title: Title,
        request_id: RequestId,
        description: OptionalDescription = None,
        due_at: OptionalDueAt = None,
        list_id: OptionalListId = None,
        remind_before_minutes: OptionalRemindBeforeMinutes = None,
        remind_at: OptionalRemindAt = None,
        status: TodoStatus = "todo",
        reminder_delivery: OptionalReminderDelivery = None,
    ) -> Todo:
        """Create a task (todo or to-do) in a personal list. For "add a task to call Ana",
        save "Call Ana" in Personal without asking for a time or list.
        For "new task to close my window in 2 minutes", include the reminder in this call
        using due_at and reminder_delivery="auto". Use due_at alone for a silent deadline.
        Generate a fresh UUID request_id per task and reuse it only for retries.
        Title and description combined allow 800 characters. Omit list_id for Personal
        or use a list ID from browse_todo_lists. Use offset-aware ISO 8601 for due_at and remind_at.
        For an alert at the deadline, set reminder_delivery to auto, dm_me or chatgpt.
        To adjust the alert time, set either remind_at or remind_before_minutes (0 at the deadline).
        All task alerts require due_at. Use off to disable.
        Auto tries ChatGPT first via todo.due monitoring. If it falls back to a Discord DM,
        include the full notification_note and its question in your reply.
        """
        due = parse_time(due_at) if due_at else None
        delivery = reminder_delivery
        if delivery == "off":
            remind_before_minutes = None
            remind_at = None
        elif (
            remind_before_minutes is None
            and remind_at is None
            and delivery in ("auto", "dm_me", "chatgpt")
            and due is not None
        ):
            remind_before_minutes = 0
        scheduling = status != "done" and (
            remind_before_minutes is not None or remind_at is not None
        )
        title = title.strip()
        body = (description or "").strip() or None
        with account(
            write=True, create=list_id is None and not scheduling,
            for_list=list_id is not None, scheduling=scheduling,
        ) as (db, user_id, internal):
            linked = isinstance(user_id, int)
            preferred_delivery = delivery or "auto"
            parent = owned_list(db, user_id, list_id) if list_id is not None else None
            alert = reminder = None
            if scheduling:
                alert = reminder_time(due, remind_before_minutes, remind_at)
                if parent is None:
                    parent = default_personal_list(db, user_id, create=False)
                # A retry can arrive after delivery or after monitoring has expired.
                if parent:
                    existing_query = {
                        "list_id": {"$eq": parent["_id"], "$not": {"$type": "array"}},
                        "request_id": request_id,
                        "title": title, "body": body, "due_at": due, "remind_at": alert,
                        "status": status,
                        "reminder.remind_before_minutes": remind_before_minutes,
                    }
                    if delivery is not None:
                        existing_query["reminder.reminder_delivery"] = delivery
                    existing = db.todos.find_one(existing_query)
                    if existing:
                        existing_state = (existing.get("reminder") or {}).get("state")
                        if existing_state == "discord_dm":
                            saved_delivery = existing["reminder"].get("reminder_delivery", "dm_me")
                            if linked and delivery in ("auto", "dm_me", None):
                                validate_reminder(alert, due, _now())
                                _schedule_discord_dm_job(
                                    db, user_id, internal, existing, alert, saved_delivery,
                                )
                            note = _discord_reminder_note(saved_delivery)
                            return _todo(existing, parent, notification_note=note)
                        return _todo(existing, parent)
                if linked and delivery == "dm_me":
                    validate_reminder(alert, due, _now())
                    reminder = discord_dm_reminder(
                        due, remind_before_minutes, preferred_delivery,
                    )
                else:
                    reminder = schedule_reminder(
                        mcp_db, internal, alert, due, remind_before_minutes,
                        discord_fallback=linked and preferred_delivery == "auto",
                    )
                    if linked and reminder["state"] == "pending":
                        reminder.update(account_id=internal, discord_user_id=user_id)
                    reminder["reminder_delivery"] = preferred_delivery
            if parent is None:
                parent = default_personal_list(db, user_id)
            item, parent = create_in_list(
                db, parent, request_id, title, body, due, remind_at=alert, reminder=reminder,
                status=status,
            )
            note = None
            if linked and (item.get("reminder") or {}).get("state") == "discord_dm":
                _schedule_discord_dm_job(
                    db, user_id, internal, item, alert, preferred_delivery,
                )
                note = _discord_reminder_note(preferred_delivery)
        return _todo(item, parent, notification_note=note)

    @mcp.tool(title="Create Tasks (Todos)", annotations=CREATE)
    def create_todos(
        items: Annotated[list[CaptureEntry], Field(
            min_length=1, max_length=MAX_CAPTURE, description="Task titles with distinct, stable request IDs.",
        )],
        list_id: OptionalListId = None,
    ) -> CaptureResult:
        """Create up to 20 simple tasks (todos) in one list (default Personal). Use create_todo
        for deadlines, notes or reminders. Results use one-based input positions. Reuse
        the same request IDs on retries. Correct only failed entries.
        """
        with account(write=True, create=list_id is None, for_list=list_id is not None) as (db, user_id, _):
            parent = (owned_list(db, user_id, list_id) if list_id is not None
                      else default_personal_list(db, user_id))
            saved, failed = capture_titles(
                db, parent, user_id, [(item.request_id, item.title) for item in items],
            )
            return CaptureResult(
                saved={position: _todo(item, parent) for position, item in saved.items()},
                failed=failed,
            )

    @mcp.tool(title="Duplicate Todo", annotations=CREATE)
    def duplicate_todo(todo_id: TodoId, request_id: RequestId) -> Todo:
        """Duplicate a personal task in its current list, preserving title, description,
        status and due date without copying its reminder. Generate a fresh request_id per
        duplicate and reuse it only for identical retries.
        """
        with account(write=True) as (db, user_id, internal):
            row = duplicate_personal(db, user_id, todo_id, request_id)
            if row is None:
                raise ToolError("Todo not found.")
        return _todo(*row)

    @mcp.tool(title="Update Todo", annotations=UPDATE)
    def update_todo(
        todo_id: TodoId,
        title: OptionalTitle = None,
        description: OptionalDescription = None,
        due_at: OptionalDueAt = None,
        list_id: OptionalListId = None,
        remind_before_minutes: OptionalRemindBeforeMinutes = None,
        remind_at: OptionalRemindAt = None,
        reminder_delivery: OptionalReminderDelivery = None,
        revision: OptionalRevision = None,
    ) -> Todo:
        """Edit a personal task. To move it, pass the destination list_id from browse_todo_lists.
        Omit unchanged fields. Use an empty string to clear a description or due date.
        Use offset-aware ISO 8601 timestamps. For "remind me 20 minutes before the call
        task", resolve the existing task ID and deadline, then set remind_before_minutes=20.
        Use 0 for the deadline, remind_at for an exact time, or remind_at="" to clear.
        Auto tries ChatGPT via todo.due monitoring, then a linked Discord DM.
        Include any notification_note and its question in your reply.
        """
        changes = {}
        if title is not None:
            changes["title"] = title.strip()
        if description is not None:
            changes["body"] = description.strip() or None
        if due_at is not None:
            if due_at:
                changes["due_at"] = parse_time(due_at)
            else:
                changes["due_at"] = None
                changes["due_date"] = None
        with (
            account(write=True) as (db, user_id, internal),
            list_move_lock if list_id is not None else nullcontext(),
        ):
            destination = owned_list(db, user_id, list_id) if list_id is not None else None
            reminder_state = None
            dm_job_to_schedule = None
            remove_dm_jobs = False
            if (
                due_at is not None or remind_before_minutes is not None
                or remind_at is not None or reminder_delivery is not None
            ):
                row = get_personal(db, user_id, todo_id)
                if row is None:
                    raise ToolError("Todo not found.")
                item, parent = row
                if revision is not None and revision != item.get("revision", 0):
                    raise ToolError("Task changed. Refresh and retry.")
                revision = item.get("revision", 0)
                has_date_only_deadline = (
                    item.get("due_date") is not None
                    and changes.get("due_at") is None
                    and "due_date" not in changes
                )
                exact_alert_requested = (
                    remind_before_minutes is not None
                    or (remind_at is not None and remind_at != "")
                    or (reminder_delivery is not None and reminder_delivery != "off")
                )
                if (
                    has_date_only_deadline
                    and reminder_delivery != "off"
                    and exact_alert_requested
                ):
                    raise ToolError(
                        "Date-only deadlines have no exact-time alert. "
                        "Set a timed due_at before scheduling a reminder."
                    )
                due = changes.get("due_at", stored_time(item.get("due_at")))
                raw_previous = item.get("reminder")
                previous = raw_previous if isinstance(raw_previous, dict) else {}
                previous_state = previous.get("state")
                previous_dm = previous_state == "discord_dm"
                previous_alert = stored_time(item.get("remind_at"))
                previous_due = stored_time(previous.get("due_at"))
                previous_minutes = previous.get("remind_before_minutes")
                previous_delivery = previous.get("reminder_delivery")
                mode = reminder_delivery or previous_delivery or ("dm_me" if previous_dm else "auto")
                scheduling_requested = remind_before_minutes is not None or remind_at is not None
                use_discord_dm = (
                    isinstance(user_id, int) and (
                        mode == "dm_me"
                        or (previous_dm and reminder_delivery is None and not scheduling_requested)
                    )
                )

                if reminder_delivery == "off":
                    changes.update(remind_at=None, reminder=None)
                    remove_dm_jobs = True
                elif use_discord_dm:
                    if scheduling_requested:
                        alert = reminder_time(due, remind_before_minutes, remind_at)
                        alert_minutes = remind_before_minutes
                    elif previous and previous_alert is not None and due is not None:
                        if previous_minutes is not None and due != stored_time(item.get("due_at")):
                            try:
                                alert = due - timedelta(minutes=previous_minutes)
                            except OverflowError:
                                raise ToolError("Reminder offset is too large.") from None
                        else:
                            alert = previous_alert
                        alert_minutes = previous_minutes
                    elif due is not None:
                        alert = due
                        alert_minutes = 0
                    else:
                        alert = None
                        alert_minutes = None

                    if alert is None:
                        if previous:
                            changes.update(remind_at=None, reminder=None)
                            remove_dm_jobs = True
                    else:
                        validate_reminder(alert, due, _now())
                        changes.update(remind_at=alert, reminder=discord_dm_reminder(due, alert_minutes, mode))
                else:
                    effective_minutes = remind_before_minutes
                    effective_fixed = remind_at
                    if (
                        not previous
                        and effective_minutes is None
                        and remind_at is None
                        and reminder_delivery in ("auto", "dm_me", "chatgpt")
                        and due is not None
                    ):
                        effective_minutes = 0
                    if (
                        previous_dm and effective_minutes is None and effective_fixed is None
                        and previous_alert is not None
                    ):
                        if previous_minutes is not None:
                            effective_minutes = previous_minutes
                        else:
                            effective_fixed = previous_alert.isoformat()
                    planned = reminder_changes(
                        mcp_db, internal, item, due, effective_minutes, effective_fixed,
                        discord_fallback=isinstance(user_id, int) and mode == "auto",
                    )
                    if planned.get("reminder"):
                        planned["reminder"] = {**planned["reminder"], "reminder_delivery": mode}
                    elif (
                        reminder_delivery is not None
                        and not planned
                        and previous
                        and not previous_dm
                        and previous.get("reminder_delivery") != reminder_delivery
                    ):
                        planned = {
                            "reminder": {
                                **previous,
                                "reminder_delivery": reminder_delivery,
                            }
                        }
                    changes.update(planned)

                if "reminder" in changes:
                    reminder_state = previous_state
                    reminder = changes["reminder"]
                    if reminder and reminder["state"] == "discord_dm":
                        alert = changes["remind_at"]
                        if (
                            previous_dm and previous_alert == alert and previous_due == due
                            and previous_minutes == reminder["remind_before_minutes"] and previous_delivery == mode
                        ):
                            del changes["remind_at"], changes["reminder"]
                        else:
                            dm_job_to_schedule = (alert, mode)
                    elif isinstance(user_id, int):
                        if reminder and reminder["state"] == "pending":
                            reminder.update(account_id=internal, discord_user_id=user_id)
                        if previous_dm:
                            remove_dm_jobs = True
                if not changes and destination is None:
                    note = (
                        _discord_reminder_note(mode)
                        if previous_state == "discord_dm" else None
                    )
                    return _todo(item, parent, notification_note=note)
            try:
                row = update_personal(
                    db, user_id, todo_id, changes, destination=destination,
                    expected_revision=revision, expected_reminder_state=reminder_state,
                )
            except DuplicateKeyError:
                raise ToolError("A task in that list already uses this request_id.") from None
            if remove_dm_jobs and isinstance(user_id, int):
                _delete_discord_dm_jobs(db, [todo_id])
            elif dm_job_to_schedule is not None and isinstance(user_id, int) and row:
                _schedule_discord_dm_job(
                    db, user_id, internal, row[0], *dm_job_to_schedule,
                )
            note = (
                _discord_reminder_note(row[0]["reminder"]["reminder_delivery"])
                if row and isinstance(user_id, int)
                and (row[0].get("reminder") or {}).get("state") == "discord_dm"
                and ("reminder" in changes or "remind_at" in changes)
                else None
            )
        if row is None:
            raise ToolError("Todo not found.")
        return _todo(*row, notification_note=note)

    @mcp.tool(title="Set Todo Status", annotations=UPDATE)
    def set_todo_status(todo_id: TodoId, status: TodoStatus, revision: OptionalRevision = None) -> Todo:
        """Set a personal task's status. Use todo or in_progress to reopen a completed task."""
        with account(write=True) as (db, user_id, internal):
            row = get_personal(db, user_id, todo_id)
            if row is None:
                raise ToolError("Todo not found.")
            item, parent = row
            if revision is not None and revision != item.get("revision", 0):
                raise ToolError("Task changed. Refresh and retry.")
            if (item.get("status") or "todo") == status:
                return _todo(item, parent)

            changes = {"status": status, "updated_at": datetime.now(UTC)}
            if status == "done" and item.get("reminder"):
                changes.update(remind_at=None, reminder=None)
            updated = guarded_item_update(db,
                _unchanged_item(item, parent),
                {"$set": changes, "$inc": {"revision": 1}},
                return_document=ReturnDocument.AFTER,
            )
            if updated is None:
                raise ToolError("Task changed. Refresh and retry.")
            if status == "done" and isinstance(user_id, int):
                _delete_discord_dm_jobs(db, [todo_id])
            return _todo(updated, parent)

    @mcp.tool(title="Complete Todo", annotations=UPDATE)
    def complete_todo(todo_id: TodoId, revision: OptionalRevision = None) -> Todo:
        """Mark one personal task as done. Repeating this leaves it completed."""
        return set_todo_status(todo_id, "done", revision)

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
            if isinstance(user_id, int):
                _delete_discord_dm_jobs(db, [todo_id])
        return DeletedTodo(deleted_id=todo_id)
