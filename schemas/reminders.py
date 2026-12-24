from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ReminderEmbed(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1)
    description: str | None = None
    thumbnail_url: str | None = None


class ReminderMessageData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str
    reminder_key: str = Field(min_length=1)
    embed: ReminderEmbed | None = None
    expires_at: str | None = None
    notify_ping_users_in_dm: bool | None = None
    source: Literal["reminder"] = "reminder"


class ReminderDestination(BaseModel):
    model_config = ConfigDict(extra="forbid")

    destination_type: Literal["channel", "private"]
    user_id: int | None = None
