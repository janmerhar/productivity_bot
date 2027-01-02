from __future__ import annotations

from pathlib import Path

from pydantic import Field, SecretStr, ValidationError, field_validator
from pydantic_settings import SettingsConfigDict

from config.mongo_env import MongoSettings, NonEmptyStr


class SlackConfigError(RuntimeError):
    """Configuration error that never includes secret values."""


class SlackSettings(MongoSettings):
    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[1] / ".env.slack",
    )

    mongo_uri: NonEmptyStr = Field(repr=False, exclude=True)
    slack_bot_token: SecretStr
    slack_app_token: SecretStr
    console_log_level: str = "INFO"

    @field_validator("slack_bot_token", "slack_app_token")
    @classmethod
    def require_non_empty_token(cls, value: SecretStr) -> SecretStr:
        token = value.get_secret_value().strip()
        if not token:
            raise ValueError("Slack token must not be empty.")
        return SecretStr(token)


def _safe_validation_details(exc: ValidationError) -> str:
    details = []
    for error in exc.errors(include_url=False):
        location = ".".join(str(part) for part in error.get("loc", ()))
        message = str(error.get("msg", "Invalid value"))
        details.append(f"{location}: {message}" if location else message)
    return "; ".join(details) or "Invalid configuration"


def load_settings() -> SlackSettings:
    try:
        return SlackSettings()
    except ValidationError as exc:
        details = _safe_validation_details(exc)
    raise SlackConfigError(f"Invalid Slack environment configuration: {details}") from None
