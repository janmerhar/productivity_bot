from typing import Literal, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator


class OneTimeSchedule2(BaseModel):
    model_config = ConfigDict(extra="forbid")

    datetime: str = Field(min_length=1)
    mode: Literal["one-time"] = "one-time"

    @field_validator("datetime", mode="before")
    @classmethod
    def _clean_datetime(cls, value: object) -> str:
        cleaned = str(value or "").strip()
        if not cleaned:
            raise ValueError("One-time schedule datetime cannot be empty.")
        return cleaned


class CronSchedule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expression: str = Field(min_length=1)
    timezone: str | None = None
    mode: Literal["cron"] = "cron"

    @field_validator("expression", mode="before")
    @classmethod
    def _clean_expression(cls, value: object) -> str:
        cleaned = str(value or "").strip()
        if not cleaned:
            raise ValueError("Cron expression cannot be empty.")
        return cleaned

    @field_validator("timezone", mode="before")
    @classmethod
    def _clean_timezone(cls, value: object) -> str | None:
        if value is None:
            return None
        return str(value).strip() or None


ScheduleConfig = Union[OneTimeSchedule2, CronSchedule]
