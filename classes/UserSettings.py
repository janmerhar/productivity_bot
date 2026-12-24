import datetime
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, field_validator


class UserSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    user_id: int
    timezone: str | None = None
    toggl_api_key: str | None = None
    toggl_workspace_id: int | None = None
    created_at: str | datetime.datetime | None = None
    updated_at: str | datetime.datetime | None = None

    @field_validator("toggl_workspace_id", mode="before")
    @classmethod
    def _coerce_toggl_workspace_id(cls, value: Any) -> int | None:
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @classmethod
    def from_document(cls, document: Mapping[str, Any] | None, user_id: int) -> "UserSettings":
        if not document:
            return cls(user_id=int(user_id))

        return cls(
            user_id=int(document.get("user_id", user_id)),
            timezone=document.get("timezone"),
            toggl_api_key=document.get("toggl_api_key"),
            toggl_workspace_id=document.get("toggl_workspace_id"),
            created_at=document.get("created_at"),
            updated_at=document.get("updated_at"),
        )

    def to_document(self) -> dict[str, Any]:
        return self.model_dump()
