from datetime import datetime
from typing import Literal

from bson import ObjectId
from pydantic import BaseModel, ConfigDict, Field


class TodoListCreate(BaseModel):
    """Shape of a newly created todo list document."""

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    name: str = Field(min_length=1, max_length=80)
    name_key: str = Field(min_length=1, max_length=80)
    scope: Literal["personal", "channel"]
    user_id: int | ObjectId
    list_type: Literal["default", "custom"] = "default"
    guild_id: int | None = None
    channel_id: int | None = None
    account_id: ObjectId | None = None
    created_at: datetime | None = None


class TodoList(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    list_type: str
    item_count: int
    revision: str


class TodoListPage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[TodoList]
    has_more: bool
