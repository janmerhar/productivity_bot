from datetime import datetime
from typing import Literal

from bson import ObjectId
from pydantic import BaseModel, ConfigDict, Field


class TodoSlackAlert(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: Literal[True] = True
    team: str = Field(min_length=1, max_length=64)
    recipient: str = Field(min_length=1, max_length=64)
    due_at: datetime


class TodoCreate(BaseModel):
    """Shape of a newly created todo document (create_in_list and add_item_to_list)."""

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    list_id: ObjectId
    title: str = Field(min_length=1, max_length=100)
    title_key: str = Field(min_length=1)
    body: str | None = None
    status: Literal["todo", "in_progress", "done"] = "todo"
    assignee_id: int | None = None
    created_by_user_id: int | ObjectId
    due_at: datetime | None = None
    due_date: str | None = None
    remind_at: datetime | None = None
    reminder: dict | None = None
    completed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    revision: int = 0
    request_id: str | None = None
    account_id: ObjectId | None = None
    slack_due_alert: TodoSlackAlert | None = None


class TodoDiscordReminder(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: Literal["discord_dm"] = "discord_dm"
    reminder_delivery: Literal["auto", "dm_me"]
    remind_before_minutes: int | None
    due_at: datetime


class TodoMonitorReminder(BaseModel):
    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    subscription_id: str
    generation: str
    event_id: str
    state: Literal["pending"] = "pending"
    attempts: int = 0
    next_attempt_at: datetime
    remind_before_minutes: int | None
    due_at: datetime


class Todo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    revision: int
    title: str
    description: str | None
    status: str
    list_id: str
    list_name: str
    due_at: str | None
    due_date: str | None = Field(default=None, exclude_if=lambda value: value is None)
    completed_at: str | None = Field(default=None, exclude_if=lambda value: value is None)
    remind_at: str | None
    remind_before_minutes: int | None
    reminder_delivery: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    notification_note: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )


class TodoPage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[Todo]
    has_more: bool
    total: int


class ClearedTodoList(BaseModel):
    model_config = ConfigDict(extra="forbid")

    list_id: str
    removed_count: int


class DeletedTodoList(BaseModel):
    model_config = ConfigDict(extra="forbid")

    deleted_id: str
    removed_count: int


class DeletedTodo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    deleted_id: str
