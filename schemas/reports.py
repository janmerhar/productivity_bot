from datetime import datetime

from bson import ObjectId
from pydantic import BaseModel, ConfigDict, Field, field_validator


class _ReportCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    guild_id: int | None
    user_id: int
    account_id: ObjectId
    channel_id: int | None
    link: str | None = None
    attachment_url: str | None = None
    created_at: str

    @field_validator("link", "attachment_url", mode="before")
    @classmethod
    def _clean_optional_text(cls, value: object) -> str | None:
        if value is None:
            return None
        return str(value).strip() or None


class BugReportCreate(_ReportCreate):
    description: str = Field(min_length=1, max_length=2000)

    @field_validator("description", mode="before")
    @classmethod
    def _clean_description(cls, value: object) -> str:
        cleaned = str(value or "").strip()
        if not cleaned:
            raise ValueError("Bug report cannot be empty.")
        return cleaned


class FeatureRequestCreate(_ReportCreate):
    request: str = Field(min_length=1, max_length=2000)

    @field_validator("request", mode="before")
    @classmethod
    def _clean_request(cls, value: object) -> str:
        cleaned = str(value or "").strip()
        if not cleaned:
            raise ValueError("Feature request cannot be empty.")
        return cleaned
