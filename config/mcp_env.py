from pathlib import Path

from pydantic import AnyHttpUrl, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from config.mongo_env import MongoSettings


class McpSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[1] / ".env.mcp",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        alias_generator=str.upper,
        populate_by_name=True,
        str_strip_whitespace=True,
        str_min_length=1,
        hide_input_in_errors=True,
    )

    mongo_uri: SecretStr | None = None

    @model_validator(mode="after")
    def resolve_mongo(self):
        overrides = {"mongo_uri": self.mongo_uri.get_secret_value()} if self.mongo_uri else {}
        mongo = MongoSettings(**overrides)
        self.mongo_uri = SecretStr(mongo.mongo_uri)
        return self


class WebhookSettings(BaseSettings):
    model_config = McpSettings.model_config

    mcp_webhook_key: SecretStr | None = None


class RemoteMcpSettings(McpSettings):
    mcp_base_url: AnyHttpUrl
    mcp_auth0_issuer: AnyHttpUrl

    @field_validator("mcp_base_url", "mcp_auth0_issuer")
    @classmethod
    def https_origin(cls, url: AnyHttpUrl) -> AnyHttpUrl:
        if (
            url.scheme != "https"
            or url.username
            or url.password
            or url.path != "/"
            or url.query is not None
            or url.fragment is not None
        ):
            raise ValueError("Expected an HTTPS origin without a path.")
        return url
