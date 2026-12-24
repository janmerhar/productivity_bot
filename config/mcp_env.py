from pydantic import PositiveInt
from pydantic_settings import BaseSettings, SettingsConfigDict


class McpSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        alias_generator=str.upper,
        populate_by_name=True,
        str_strip_whitespace=True,
        str_min_length=1,
        hide_input_in_errors=True,
    )

    mongo_uri: str
    mongo_db: str
    mcp_discord_user_id: PositiveInt | None = None
