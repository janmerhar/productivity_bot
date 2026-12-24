from typing import Literal

from bson import ObjectId
from pydantic import BaseModel, ConfigDict, Field


class HabitTaskData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    habit_id: str = Field(min_length=1)


class TodoReminderTaskData(BaseModel):
    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    task_id: str = Field(min_length=1)
    reminder_delivery: Literal["auto", "channel", "dm_me", "dm_assignee", "off"]
    created_by_user_id: int | ObjectId | None = None
    assignee_id: int | None = None
    source_channel_id: int | None = None
