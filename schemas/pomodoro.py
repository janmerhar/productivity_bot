import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_serializer


class PomodoroJobData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["focus", "break"]
    duration: str = Field(min_length=1)
    total_duration_minutes: str = Field(min_length=1)
    user: str = Field(min_length=1)
    auto_cycle: bool = False
    streak: int = 0
    focus_duration: str | None = None
    break_duration: str | None = None


class PomodoroStopResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    message: str
    streak: int = 0
    focus_duration: int | None = None
    break_duration: int | None = None


class PomodoroExtendResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    message: str
    end_time: datetime.datetime | None = None
    duration_minutes: int | None = None
    mode: Literal["focus", "break"] | None = None


class PomodoroPauseResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    message: str
    mode: Literal["focus", "break"] | None = None
    duration_minutes: int | None = None
    remaining_minutes: int | None = None
    remaining_seconds: int | None = None


class PomodoroResumeResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    message: str
    mode: Literal["focus", "break"] | None = None
    end_time: datetime.datetime | None = None
    duration_minutes: int | None = None


class PomodoroState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exists: bool
    mode: Literal["focus", "break"] = "focus"
    end_time: datetime.datetime | None = None
    duration_minutes: int | None = None
    is_paused: bool = False
    auto_cycle_enabled: bool = False
    focus_duration: int | None = None
    break_duration: int | None = None
    streak: int = 0


class PomodoroNotification(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str
    session_id: str
    mode: str
    completed_at: str
    state: str
    attempts: int


class NotificationFailure(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str
    session_id: str
    completed_at: str


class Pomodoro(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: str
    session_id: str | None = None
    mode: Literal["focus", "break"] | None = None
    duration_minutes: int | None = None
    end_at: str | None = None
    remaining_seconds: int | None = None
    streak: int | None = None
    best_streak: int | None = None
    auto_cycle: bool | None = None
    focus_minutes: int | None = None
    break_minutes: int | None = None
    notifications: list[PomodoroNotification] = Field(default_factory=list)
    notification_failure: NotificationFailure | None = None
    notification_failure_count: int = 0

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        if self.state == "empty":
            return {"state": "empty"}
        return handler(self)
