"""Local account credentials and token lifetimes."""

from datetime import timedelta
from urllib.parse import urlsplit

from mcp.server.auth.routes import validate_issuer_url
from pydantic import (
    UUID7,
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)

from octomate.types.auth import OAuthScope


def valid_redirect(uri: str) -> bool:
    try:
        parsed = urlsplit(uri)
        _ = parsed.port
    except ValueError:
        return False
    if (
        "#" in uri
        or parsed.username is not None
        or parsed.password is not None
        or any(c.isspace() or ord(c) < 32 for c in uri)
        or "\\" in uri
    ):
        return False
    return bool(parsed.hostname) and (
        parsed.scheme == "https"
        or (
            parsed.scheme == "http"
            and parsed.hostname in {"127.0.0.1", "::1", "localhost"}
        )
    )


def redirect_matches(requested: str, registered: str) -> bool:
    if requested == registered:
        return True
    # Native clients may choose an ephemeral loopback port (RFC 8252 section 7.3).
    if not valid_redirect(requested):
        return False
    actual, expected = urlsplit(requested), urlsplit(registered)
    return (
        actual.scheme == expected.scheme == "http"
        and actual.hostname == expected.hostname
        and actual.hostname in {"127.0.0.1", "::1"}
        and actual.path == expected.path
        and actual.query == expected.query
    )


class OAuthClientConfig(BaseModel):
    """Deployment-managed public client registration and consent policy."""

    name: str = Field(min_length=1, max_length=200)
    redirect_uris: list[str] = Field(min_length=1)
    scopes: list[OAuthScope] = Field(min_length=1)
    resources: list[str] = Field(
        min_length=1,
        description="Exact OAuth resource identifiers this client may request.",
    )
    require_consent: bool = Field(
        default=True,
        description="Require user approval; disable only for deployment-trusted clients with HTTPS callbacks.",
    )

    @field_validator("redirect_uris")
    @classmethod
    def validate_redirects(cls, value: list[str]) -> list[str]:
        if not all(valid_redirect(uri) for uri in value):
            raise ValueError(
                "OAuth callbacks must use HTTPS or loopback HTTP without credentials or fragments"
            )
        return value

    @model_validator(mode="after")
    def trusted_callbacks(self) -> "OAuthClientConfig":
        if not self.require_consent and any(
            urlsplit(uri).scheme != "https" for uri in self.redirect_uris
        ):
            raise ValueError("Automatic approval requires exact HTTPS callbacks")
        return self


class LocalAuthConfig(BaseModel, extra="forbid"):
    """Deployment policy for passwordless local authentication."""

    enabled: bool = Field(
        default=False,
        description="Opt in to local authentication. This setting alone grants no session.",
    )


class AuthConfig(BaseModel):
    """Deployment-owned credentials and token settings."""

    model_config = ConfigDict(hide_input_in_errors=True)

    local: LocalAuthConfig = Field(
        default_factory=LocalAuthConfig,
        description="Passwordless local authentication settings.",
    )
    invitation_lifetime: timedelta = Field(
        default=timedelta(days=7),
        gt=timedelta(0),
        description="Lifetime of an anonymous, single-use registration invitation.",
    )

    access_token_salt: SecretStr = Field(
        min_length=16, description="Secret appended before hashing access tokens."
    )
    access_token_lifetime: timedelta = Field(
        default=timedelta(minutes=15),
        gt=timedelta(0),
        description="Lifetime of an issued access token.",
    )

    refresh_token_salt: SecretStr = Field(
        min_length=16, description="Secret appended before hashing refresh tokens."
    )
    session_lifetime: timedelta = Field(
        default=timedelta(days=15),
        gt=timedelta(0),
        description="Absolute session lifetime; refresh does not extend it.",
    )
    cookie_secure: bool = Field(
        default=True, description="Require HTTPS for browser session cookies."
    )
    oauth_authorization_lifetime: timedelta = Field(
        default=timedelta(minutes=5),
        gt=timedelta(0),
        le=timedelta(minutes=10),
        description="Lifetime of pending OAuth consent and, after approval, its single-use code.",
    )
    oauth_issuer_url: AnyHttpUrl | None = Field(
        default=None,
        description="Public origin for inbound OAuth. Enables native-app, harness and CLI authorization; HTTPS except for local development.",
    )

    oauth_ui_url: AnyHttpUrl | None = Field(
        default=None,
        description="Trunkline origin for OAuth sign-in, consent and cross-origin OAuth client requests; defaults to the issuer origin when Trunkline is served there.",
    )

    @field_validator("oauth_issuer_url", "oauth_ui_url")
    @classmethod
    def validate_oauth_issuer(cls, value: AnyHttpUrl | None) -> AnyHttpUrl | None:
        if value is not None:
            validate_issuer_url(value)
            if value.path not in {None, "/"} or value.username or value.password:
                raise ValueError("OAuth origins must not contain a path or credentials")
        return value

    oauth_clients: dict[UUID7, OAuthClientConfig] = Field(
        default_factory=dict,
        description="Pre-registered public OAuth clients keyed by stable UUIDv7 client IDs. Trust policy is deployment-owned and cannot be set by dynamic registration.",
    )

    @property
    def oauth_client_origins(self) -> list[str]:
        """Browser origins allowed to call public OAuth and bearer MCP endpoints."""
        if self.oauth_issuer_url is None:
            return []
        urls = [str(self.oauth_ui_url or self.oauth_issuer_url)]
        urls.extend(
            uri
            for client in self.oauth_clients.values()
            for uri in client.redirect_uris
        )
        return sorted(
            {
                urlsplit(str(AnyHttpUrl(uri)))
                ._replace(path="", query="", fragment="")
                .geturl()
                for uri in urls
            }
        )

    oauth_grant_idle_lifetime: timedelta = Field(
        default=timedelta(days=30),
        gt=timedelta(0),
        description="Idle lifetime of native-app, harness and CLI OAuth grants, renewed by successful token refresh; no absolute lifetime.",
    )

    api_key_prefix: str = Field(
        default="omk_", description="Prefix prepended to newly issued API keys."
    )
    api_key_salt: SecretStr = Field(
        min_length=16, description="Secret appended before hashing personal API keys."
    )
    runtime_api_key_lifetime: timedelta = Field(
        default=timedelta(days=1),
        gt=timedelta(0),
        description="Idle lifetime of a runtime API key, extended by acquisition and successful authentication.",
    )
