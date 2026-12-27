import datetime

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ParsedTogglTimeEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    start: datetime.datetime
    stop: datetime.datetime
    duration_seconds: int = Field(gt=0)

    @model_validator(mode="after")
    def _validate_range(self) -> "ParsedTogglTimeEntry":
        if self.stop <= self.start:
            raise ValueError("`stop` must be later than `start`.")
        if self.duration_seconds != int((self.stop - self.start).total_seconds()):
            raise ValueError("Duration must match the parsed start and stop times.")
        return self
