from datetime import datetime
from typing import Literal

from bson import ObjectId
from pydantic import BaseModel, ConfigDict, Field


class TodoCreate(BaseModel):
    """Shape of a newly created todo document (create_in_list and add_item_to_list)."""

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    list_id: ObjectId
    title: str = Field(min_length=1, max_length=100)
    title_key: str = Field(min_length=1, max_length=100)
    body: str | None = None
    status: Literal["todo", "in_progress", "done"] = "todo"
    assignee_id: int | None = None
    created_by_user_id: int | ObjectId
    due_at: datetime | None = None
    remind_at: datetime | None = None
    reminder: dict | None = None
    completed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    revision: int = 0
    request_id: str | None = None
    account_id: ObjectId | None = None
