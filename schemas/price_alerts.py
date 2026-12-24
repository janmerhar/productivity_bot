from datetime import datetime
from typing import Literal

from bson import ObjectId
from pydantic import BaseModel, ConfigDict, Field, field_validator


class PriceAlertCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    asset_type: Literal["stock", "crypto"]
    symbol: str = Field(min_length=1)
    target_price: float = Field(gt=0, allow_inf_nan=False)
    condition: Literal["above", "below"]
    currency: str | None = None
    guild_id: int | None = None
    channel_id: int | None = None
    destination_type: Literal["channel", "dm"] = "channel"
    user_id: int
    account_id: ObjectId
    active: bool = True
    paused: bool = False
    created_at: datetime
    expires_at: datetime | None = None
    triggered_at: datetime | None = None
    triggered_price: float | None = None

    @field_validator("symbol", mode="before")
    @classmethod
    def _clean_symbol(cls, value: object) -> str:
        cleaned = str(value or "").strip()
        if not cleaned:
            raise ValueError("Alert symbol cannot be empty.")
        return cleaned

    @field_validator("currency", mode="before")
    @classmethod
    def _clean_currency(cls, value: object) -> str | None:
        if value is None:
            return None
        return str(value).strip() or None


class PriceAlertUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_price: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    condition: Literal["above", "below"] | None = None
    destination_type: Literal["channel", "dm"] | None = None
    channel_id: int | None = None
    expires_at: datetime | None = None
    clear_expires_at: bool = False
