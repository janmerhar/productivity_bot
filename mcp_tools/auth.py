from dataclasses import dataclass
import re

from fastmcp.exceptions import ToolError
from fastmcp.server.auth.providers.auth0 import Auth0MCPProvider
from fastmcp.server.dependencies import get_access_token

from config.mcp_env import RemoteMcpSettings


@dataclass(frozen=True)
class Identity:
    issuer: str
    subject: str
    can_write: bool
    discord_user_id: int | None = None


class TodoAuthProvider(Auth0MCPProvider):
    def __init__(self, settings: RemoteMcpSettings):
        # FastMCP binds the token audience to the public /mcp URL.
        super().__init__(
            config_url=f"{settings.mcp_auth0_issuer}.well-known/openid-configuration",
            base_url=settings.mcp_base_url,
            required_scopes=["read:todos"],
            scopes_supported=["read:todos", "write:todos"],
        )
        if self.issuer != str(settings.mcp_auth0_issuer).rstrip("/"):
            raise ValueError("Unexpected Auth0 discovery issuer.")

    def get_challenge_scopes(self, required_scopes: list[str] | None = None) -> list[str]:
        # Request both permissions at connection time, while accepting read-only grants.
        return self.scopes_supported if required_scopes is None else required_scopes


def auth0_identity(*, discord_claim: str | None = None, discord_client_id: str | None = None) -> Identity:
    token = get_access_token()
    if token is None or token.expires_at is None:
        raise ToolError("Sign in to access your tasks.")
    issuer = token.claims.get("iss")
    subject = token.claims.get("sub")
    if (
        not isinstance(issuer, str)
        or not issuer.startswith("https://")
        or not isinstance(subject, str)
        or not subject.strip()
        or subject.endswith("@clients")
    ):
        raise ToolError("A personal account is required.")

    # Auth0 permissions can exceed the scopes delegated to this client.
    scope = token.claims.get("scope")
    scopes = scope.split() if isinstance(scope, str) else []
    if "read:todos" not in scopes:
        raise ToolError("Task read access required.")
    discord_id = None
    match = re.fullmatch(r"oauth2\|discord\|([1-9][0-9]{0,18})", subject)
    if match and int(match[1]) <= 2**63 - 1:
        discord_id = int(match[1])
    elif discord_claim and discord_client_id and token.claims.get("azp") == discord_client_id:
        value = token.claims.get(discord_claim)
        if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}", value) and int(value) <= 2**63 - 1:
            discord_id = int(value)
    return Identity(issuer, subject, "write:todos" in scopes, discord_id)
