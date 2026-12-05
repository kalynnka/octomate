"""GitHub integration configuration."""

from typing import Literal

from pydantic import field_validator

from octomate.config.mcp.base import OAuthMcpConfig
from octomate.types.oauth import HttpsUrl


class GithubConfig(OAuthMcpConfig[Literal["github"]]):
    """GitHub integration with per-user repository access and an MCP preset."""

    type: Literal["github"] = "github"

    @field_validator("url")
    @classmethod
    def validate_github_endpoint(cls, url: HttpsUrl) -> HttpsUrl:
        if (
            url.host != "api.githubcopilot.com"
            or url.port != 443
            or url.username is not None
            or url.password is not None
            or url.query is not None
            or url.fragment is not None
            or not (url.path == "/mcp" or (url.path or "").startswith("/mcp/"))
        ):
            raise ValueError(
                "GitHub MCP URL must use https://api.githubcopilot.com/mcp without credentials, query, or fragment"
            )
        return url
