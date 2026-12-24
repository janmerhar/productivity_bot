from typing import Literal

from bson import ObjectId
from pydantic import BaseModel, ConfigDict, Field, field_validator


class HabitCompletion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timestamp: str
    mode: Literal["complete", "skip", "incomplete"]


class _HabitFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope: Literal["channel", "personal"]
    guild_id: int | None = None
    channel_id: int | None = None
    name: str = Field(min_length=1)
    description: str | None = None

    @field_validator("name", mode="before")
    @classmethod
    def _clean_name(cls, value: object) -> str:
        cleaned = str(value or "").strip()
        if not cleaned:
            raise ValueError("Habit name cannot be empty.")
        return cleaned

    @field_validator("description", mode="before")
    @classmethod
    def _clean_description(cls, value: object) -> str | None:
        if value is None:
            return None
        return str(value).strip() or None


class HabitCreate(_HabitFields):
    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    user_id: int
    account_id: ObjectId
    created: str
    completitions: list[HabitCompletion] = Field(default_factory=list)


class HabitUpdate(_HabitFields):
    pass
