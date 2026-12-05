"""The shapes every MCP tentacle's config shares: the server and the name its
tools are listed under, with either one operator credential or a person's own
linked account behind it."""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    model_validator,
)
from typing_extensions import TypeVar

from octomate.types.oauth import HttpsUrl


class McpConfig[Kind: str](BaseModel):
    """What every MCP tentacle is configured with: the server, and the name its
    tools are listed under."""

    type: Kind
    enabled: bool = True


class BareMcpConfig(McpConfig[Literal["bare"]]):
    """A vendor's MCP server spoken to with one operator credential for every
    caller: the deployment's identity, not the person's."""

    type: Literal["bare"] = "bare"
    url: str
    token: SecretStr | None = None


class DiscoveredOAuthMcpConfig(McpConfig[Literal["oauth_discovery"]]):
    """OAuth settings discovered from the resource server, using DCR or CIMD."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["oauth_discovery"] = "oauth_discovery"
    url: HttpsUrl


class DeviceFlowConfig(BaseModel):
    """A provider's device authorization flow: its endpoints and client auth."""

    type: Literal["device"] = "device"
    device_authorization_endpoint: HttpsUrl
    token_endpoint: HttpsUrl
    token_endpoint_auth_method: Literal[
        "none", "client_secret_basic", "client_secret_post"
    ] = "none"


class AuthorizationCodeFlowConfig(BaseModel):
    """A provider's authorization-code flow: its endpoints and client auth."""

    type: Literal["authorization_code"] = "authorization_code"
    authorization_endpoint: HttpsUrl
    token_endpoint: HttpsUrl
    token_endpoint_auth_method: Literal[
        "none", "client_secret_basic", "client_secret_post"
    ] = "none"


OAuthKind = TypeVar("OAuthKind", bound=str, default=Literal["oauth"])


class OAuthMcpConfig(McpConfig[OAuthKind]):
    """A configured OAuth application whose grants belong to individual users."""

    type: Annotated[OAuthKind, Field(default="oauth")]
    url: HttpsUrl
    client_id: str = Field(min_length=1)
    client_secret: SecretStr | None = None
    scopes: list[str] = Field(
        default_factory=list,
        description="Access requested when connecting. Widening it requires reauthorization.",
    )
    scope_separator: Literal[" ", ","] = Field(
        default=" ",
        description="Delimiter used in the provider's token response scopes.",
    )
    invalid_credentials_errors: list[str] = Field(
        default_factory=lambda: ["invalid_grant", "invalid_client"],
        description="OAuth error codes that require reconnecting instead of retrying a refresh.",
    )
    flows: list[
        Annotated[
            DeviceFlowConfig | AuthorizationCodeFlowConfig, Field(discriminator="type")
        ]
    ] = Field(
        min_length=1,
        description="Available authorization flows; the first is the default.",
    )

    @model_validator(mode="after")
    def validate_client_authentication(self) -> Self:
        if len({flow.type for flow in self.flows}) != len(self.flows):
            raise ValueError("OAuth flow types must be unique")
        if all(flow.token_endpoint_auth_method == "none" for flow in self.flows):
            if self.client_secret is not None:
                raise ValueError(
                    "client_secret requires a token endpoint authentication method"
                )
        elif self.client_secret is None or not self.client_secret.get_secret_value():
            raise ValueError(
                "the token endpoint authentication method requires client_secret"
            )
        return self
