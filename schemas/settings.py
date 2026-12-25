from bson import ObjectId
from pydantic import BaseModel, ConfigDict, Field


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timezone: str | None = None


class SettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    account_id: ObjectId
    user_id: int | None = None
    timezone: str = Field(min_length=1, max_length=100)
    updated_at: str
