from pydantic import AnyHttpUrl, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEVELOPMENT_USER_ID = "development"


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

    mcp_mongo_uri: SecretStr
    mcp_mongo_db: str


class WebhookSettings(BaseSettings):
    model_config = McpSettings.model_config

    mcp_webhook_key: SecretStr | None = None


class LocalMcpSettings(McpSettings):
    mcp_local_user_id: str = DEVELOPMENT_USER_ID
    # Either remote setting requires full Auth0 validation unless --local was explicit.
    mcp_base_url: str | None = None
    mcp_auth0_issuer: str | None = None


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
