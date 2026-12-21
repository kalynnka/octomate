"""Configured MCP declarations from which users create their own MCPs."""

from __future__ import annotations

from functools import cached_property
from typing import TYPE_CHECKING, Literal

from mcp.shared.auth import OAuthClientInformationFull
from pydantic import UUID7, SecretStr

from octomate.config.github import GithubConfig
from octomate.config.mcp import (
    BareMcpConfig,
    DiscoveredOAuthMcpConfig,
    McpConfigVariant,
    OAuthMcpConfig,
)
from octomate.config.mcp.base import AuthorizationCodeFlowConfig, DeviceFlowConfig
from octomate.managers.oauth import OAuthConnector, OAuthManager
from octomate.mcp.discovery import McpHeaders
from octomate.oauth.base import McpBearerAuth
from octomate.oauth.flows import (
    AuthorizationCodeFlow,
    DeviceAuthorizationFlow,
    OAuthTokenExchange,
)
from octomate.oauth.mcp import McpOAuthDiscovery
from octomate.schemas.mcp import McpTentacleInfo
from octomate.schemas.oauth import DirectHttpOAuthCallbackTransport
from octomate.schemas.user import User
from octomate.tentacles.base import Tentacle

if TYPE_CHECKING:
    from octomate.base import Octomate


class McpTentacle(Tentacle):
    """Connection settings and tool instructions offered for installation."""

    auth_kind: Literal["none", "bearer", "oauth"] = "none"
    token: SecretStr | None = None
    label: str
    upstream: str
    instructions: str

    @property
    def log_names(self) -> tuple[str, ...]:
        return (type(self).__module__.removesuffix(".base"),)

    @cached_property
    def info(self) -> McpTentacleInfo:
        return McpTentacleInfo(
            id=self.id,
            name=self.label,
            url=self.upstream,
            auth_kind=self.auth_kind,
        )

    @property
    def serving(self) -> bool:
        """Whether this tentacle's tools are served at all; a channel may say no."""
        return True

    @property
    def headers(self) -> McpHeaders:
        """Non-secret `(name, value)` HTTP header pairs sent to the upstream MCP
        server on every request.

        Because these headers can affect what upstream exposes, they also
        participate directly in catalog and discovery caching.
        """
        return ()

    def oauth_bearer_auth(
        self,
        *,
        manager: OAuthManager,
        user: User,
        mcp_id: UUID7,
        url: str,
    ) -> McpBearerAuth:
        """Bearer auth handler for upstream OAuth MCP requests."""
        return McpBearerAuth(
            manager=manager,
            user=user,
            mcp_id=mcp_id,
            connector_id=self.id,
            url=url,
        )


class OAuthMcpTentacle(McpTentacle):
    """An MCP backed by per-user OAuth authorization."""

    auth_kind = "oauth"


class BareMcpTentacle(McpTentacle):
    """An MCP offered with an optional operator bearer token."""

    def __init__(
        self,
        id: str,
        octomate: Octomate,
        *,
        url: str,
        token: SecretStr | None = None,
    ) -> None:
        super().__init__(id=id, octomate=octomate)
        self.label = id
        self.upstream = url
        self.instructions = ""
        self.token = token
        self.auth_kind = "bearer" if token is not None else "none"


def build_mcp(
    id: str, config: McpConfigVariant | GithubConfig, octomate: Octomate
) -> McpTentacle:
    """Build a tentacle and register any configured OAuth application."""
    match config:
        case BareMcpConfig():
            return BareMcpTentacle(id, octomate, url=config.url, token=config.token)
        case DiscoveredOAuthMcpConfig():
            if octomate.oauth.callback_base_uri is None:
                raise ValueError(
                    "Configure oauth.callback_base_uri for OAuth discovery"
                )
            octomate.oauth.register(
                OAuthConnector(
                    id=id,
                    mcp_url=config.url,
                    flows=[
                        AuthorizationCodeFlow(
                            tokens=McpOAuthDiscovery(
                                url=config.url,
                                httpx_client_factory=octomate.oauth.httpx_client_factory,
                                client_metadata_url=octomate.oauth.client_metadata_url,
                            ),
                            authorization_lifetime=octomate.oauth.authorization_lifetime,
                        )
                    ],
                    callback_transport=DirectHttpOAuthCallbackTransport(
                        octomate.oauth.callback_base_uri
                    ),
                )
            )
        case OAuthMcpConfig():
            flows: list[DeviceAuthorizationFlow | AuthorizationCodeFlow] = []
            callback = None
            for flow_config in config.flows:
                tokens = OAuthTokenExchange(
                    authorization_endpoint=flow_config.authorization_endpoint
                    if isinstance(flow_config, AuthorizationCodeFlowConfig)
                    else None,
                    token_endpoint=flow_config.token_endpoint,
                    client=OAuthClientInformationFull(
                        client_id=config.client_id,
                        client_secret=config.client_secret.get_secret_value()
                        if config.client_secret is not None
                        else None,
                        token_endpoint_auth_method=flow_config.token_endpoint_auth_method,
                    ),
                    scopes=config.scopes,
                    scope_separator=config.scope_separator,
                    invalid_credentials_errors=config.invalid_credentials_errors,
                    httpx_client_factory=octomate.oauth.httpx_client_factory,
                )
                match flow_config:
                    case DeviceFlowConfig():
                        flow = DeviceAuthorizationFlow(
                            device_authorization_endpoint=flow_config.device_authorization_endpoint,
                            tokens=tokens,
                        )
                    case AuthorizationCodeFlowConfig():
                        if octomate.oauth.callback_base_uri is None:
                            raise ValueError(
                                "Configure oauth.callback_base_uri for authorization-code MCPs"
                            )
                        flow = AuthorizationCodeFlow(
                            tokens=tokens,
                            authorization_lifetime=octomate.oauth.authorization_lifetime,
                        )
                        callback = DirectHttpOAuthCallbackTransport(
                            octomate.oauth.callback_base_uri
                        )
                flows.append(flow)
            octomate.oauth.register(
                OAuthConnector(
                    id=id, mcp_url=config.url, flows=flows, callback_transport=callback
                )
            )
    tentacle: OAuthMcpTentacle
    if isinstance(config, GithubConfig):
        # GitHub inherits the MCP bases defined here, so load it only when configured.
        from octomate.tentacles.github import GithubTentacle

        tentacle = GithubTentacle(id=id, octomate=octomate)
    else:
        tentacle = OAuthMcpTentacle(id=id, octomate=octomate)
        tentacle.label = id
        tentacle.instructions = ""
    tentacle.upstream = str(config.url)
    return tentacle
