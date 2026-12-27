from typing import Annotated

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field


def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    return str(value).strip() or None


def _optional_lower(value: object) -> str | None:
    cleaned = _optional_text(value)
    return cleaned.lower() if cleaned else None


def _symbol_list(value: object) -> list[str] | None:
    if not isinstance(value, list):
        return None
    return [str(item or "").strip().upper() for item in value]


def _arguments_dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


OptionalText = Annotated[str | None, BeforeValidator(_optional_text)]
OptionalLower = Annotated[str | None, BeforeValidator(_optional_lower)]
SymbolList = Annotated[list[str] | None, BeforeValidator(_symbol_list)]
ArgumentsDict = Annotated[dict, BeforeValidator(_arguments_dict)]


class _Payload(BaseModel):
    model_config = ConfigDict(extra="ignore")


class ReminderTimePayload(_Payload):
    time: OptionalText = None


class DueDatePayload(_Payload):
    due: OptionalText = None


class DatetimePayload(_Payload):
    datetime: OptionalText = None


class ExpiresAtPayload(_Payload):
    expires_at: OptionalText = None


class TimezonePayload(_Payload):
    timezone: OptionalText = None


class ReminderSchedulePayload(_Payload):
    kind: OptionalLower = None
    cron: OptionalText = None
    datetime: OptionalText = None


class CronPayload(_Payload):
    cron: OptionalText = None


class StockCandidatesPayload(_Payload):
    symbols: SymbolList = None


class CommandQueryPayload(_Payload):
    command: OptionalText = None
    arguments: ArgumentsDict = Field(default_factory=dict)
