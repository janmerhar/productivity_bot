from collections.abc import Mapping
from datetime import datetime
from typing import Any, Literal

from bson import ObjectId
from pydantic import BaseModel, ConfigDict, Field, model_validator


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


class ReminderSchedule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    remind_at: str | None = None
    cron: str | None = None
    timezone: str | None = None
    expires_at: str | None = None

    @model_validator(mode="after")
    def _one_schedule_mode(self) -> "ReminderSchedule":
        if self.remind_at is not None:
            if self.cron is not None or self.timezone is not None:
                raise ValueError("Choose remind_at or cron with timezone.")
        elif not self.cron or not self.timezone:
            raise ValueError("Provide a five-field cron expression and IANA timezone.")
        return self

    @classmethod
    def from_document(cls, data: Mapping[str, Any]) -> "ReminderSchedule":
        return cls(
            remind_at=data.get("remind_at"),
            cron=data.get("cron"),
            timezone=data.get("timezone"),
            expires_at=data.get("expires_at"),
        )

    def to_document(self) -> dict[str, Any]:
        if self.remind_at is not None:
            return {"remind_at": self.remind_at, "expires_at": self.expires_at}
        return {
            "cron": self.cron,
            "timezone": self.timezone,
            "expires_at": self.expires_at,
        }


class StandaloneReminderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    owner: ObjectId
    request_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    description: str | None = None
    schedule: ReminderSchedule
    duplicate_of: str | None = None

    def to_document(self) -> dict[str, Any]:
        document = {
            "owner": self.owner,
            "request_id": self.request_id,
            "title": self.title,
            "description": self.description,
            "schedule": self.schedule.to_document(),
        }
        if self.duplicate_of is not None:
            document["duplicate_of"] = self.duplicate_of
        return document


class StandaloneReminderDelivery(BaseModel):
    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    event_id: str
    subscription_id: str
    generation: str
    state: str = "pending"
    attempts: int = 0
    next_attempt_at: datetime | None = None
    claim_token: str | None = None

    def to_document(self) -> dict[str, Any]:
        return self.model_dump(exclude_none=True)


class StandaloneReminderDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    owner: ObjectId
    request_id: str
    title: str
    description: str | None
    schedule: ReminderSchedule
    request: StandaloneReminderRequest
    revision: int = 0
    status: str = "active"
    next_occurrence: datetime | None = None
    paused_until: datetime | None = None
    delivery: StandaloneReminderDelivery
    duplicate_of: str | None = None

    def to_document(self) -> dict[str, Any]:
        document = {
            "owner": self.owner,
            "request_id": self.request_id,
            "title": self.title,
            "description": self.description,
            "schedule": self.schedule.to_document(),
            "request": self.request.to_document(),
            "revision": self.revision,
            "status": self.status,
            "next_occurrence": self.next_occurrence,
            "delivery": self.delivery.to_document(),
        }
        if self.duplicate_of is not None:
            document["duplicate_of"] = self.duplicate_of
        if self.status == "paused" or self.paused_until is not None:
            document["paused_until"] = self.paused_until
        return document


class Reminder(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    revision: int
    title: str
    description: str | None
    status: str
    next_occurrence: str | None
    remind_at: str | None
    cron: str | None
    timezone: str | None
    expires_at: str | None
    paused_until: str | None
    notification_note: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )


class ReminderPage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[Reminder]
    has_more: bool


class DeletedReminder(BaseModel):
    model_config = ConfigDict(extra="forbid")

    deleted_id: str


class ChangedCount(BaseModel):
    model_config = ConfigDict(extra="forbid")

    changed_count: int


class BulkResumeResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    changed_count: int
    skipped_count: int
