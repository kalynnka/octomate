"""MCP installations: their auth variants, install requests, authorization results
and summaries."""

from __future__ import annotations

from datetime import UTC, datetime
from functools import cached_property
from typing import Annotated, Literal, Self

from arcanus import BaseTransmuter, Identity
from fastmcp.apps import AppConfig, ResourceCSP
from mcp.types import CallToolResult, Resource, Tool
from pydantic import (
    UUID7,
    AliasChoices,
    AliasPath,
    AnyUrl,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SecretStr,
    UrlConstraints,
    ValidateAs,
    ValidationInfo,
    computed_field,
    field_validator,
    model_validator,
)
from uuid_utils.compat import uuid7

from octomate.models import mcp as mcp_models
from octomate.models.mcp_catalog import McpCatalog as McpCatalogModel
from octomate.schemas.base import sqlalchemy_materia
from octomate.types.oauth import HttpsUrl, OAuthConnectionStatus, OAuthFlowKind


class McpAppToolMeta(BaseModel):
    """Extract the app URI, including the SDK's legacy spelling.

    Unrelated metadata is ignored here and preserved on the original Tool.
    """

    resource_uri: Annotated[AnyUrl, UrlConstraints(allowed_schemes=["ui"])] | None = (
        Field(
            default=None,
            validation_alias=AliasChoices(
                AliasPath("ui", "resourceUri"), "ui/resourceUri"
            ),
            description="The UI resource advertised by a tool, when present.",
        )
    )


class McpAppResultMeta(BaseModel):
    """The proxy's saved artifact reference, carried back with its tool result."""

    model_config = ConfigDict(validate_by_name=True)

    artifact_message_id: UUID7 | None = Field(
        default=None,
        validation_alias="octomate/artifactMessageId",
        serialization_alias="octomate/artifactMessageId",
        description="Ledger reference created by the proxy for this tool call.",
    )
    capture_id: UUID7 | None = Field(
        default=None,
        validation_alias="octomate/captureId",
        serialization_alias="octomate/captureId",
        description="Saved native artifact awaiting its transcript's ledger entry.",
    )


class NativeAppCall(BaseModel):
    agent_id: str = Field(description="Configured agent that issued the request.")
    call_id: str = Field(description="Native tool call, distinct for each nested call.")
    session_id: str | None = Field(
        default=None, description="Originating session when supplied by the agent."
    )
    run_id: str | None = Field(
        default=None, description="Originating turn when supplied by the agent."
    )
    item_id: str | None = Field(
        default=None, description="Response item containing the tool call."
    )


class McpAppInvocation(BaseModel):
    """A completed MCP app call, retained independently of its content source.

    The tool declaration and complete result are snapshots: replay needs neither
    another tool call nor a namespace lookup that could resolve a replacement
    installation. The artifact's source determines how its UI resource is loaded.
    """

    provider_name: str = Field(
        description="The installation's display name or runtime server name at execution."
    )
    tool: Tool | None = Field(
        default=None,
        description="The upstream tool declaration when supplied by the runtime.",
    )
    resource_uri: Annotated[AnyUrl, UrlConstraints(allowed_schemes=["ui"])] = Field(
        description="The UI resource declared by the tool.",
    )
    arguments: dict[str, JsonValue] = Field(
        description="Original arguments passed to the upstream tool, without clipping."
    )
    result: CallToolResult = Field(
        description="Complete upstream result, including structured content and metadata."
    )
    native_call: NativeAppCall | None = Field(
        default=None,
        description="Runtime identity verified against a native transcript before linking.",
    )


class McpAppResourceCSP(ResourceCSP):
    """Declared origins, restricted to HTTP(S) and network-only WS(S) sources.

    Subdomain wildcards are supported. CSP keywords, credentials, paths, queries,
    fragments, and directive separators are refused before header construction.
    """

    model_config = ConfigDict(from_attributes=True)

    @field_validator(
        "connect_domains", "resource_domains", "frame_domains", "base_uri_domains"
    )
    @classmethod
    def validate_domains(
        cls, domains: list[str] | None, info: ValidationInfo
    ) -> list[str] | None:
        if domains is None:
            return None
        schemes = {"http", "https"}
        if info.field_name == "connect_domains":
            schemes.update({"ws", "wss"})
        validated = []
        for domain in domains:
            if any(char.isspace() or char in ";,'\"\\" for char in domain):
                raise ValueError("CSP sources must be HTTP(S) or WS(S) origins")
            url = AnyUrl(domain)
            if (
                url.scheme not in schemes
                or url.host is None
                or "*" in url.host.removeprefix("*.")
                or url.username is not None
                or url.password is not None
                or url.path not in {None, "/"}
                or url.query is not None
                or url.fragment is not None
            ):
                raise ValueError("CSP sources must be HTTP(S) or WS(S) origins")
            validated.append(str(url).removesuffix("/"))
        return validated


class McpAppResourceUI(AppConfig):
    """Resource UI metadata; requested permissions and domains are not grants."""

    csp: (
        Annotated[ResourceCSP, ValidateAs(McpAppResourceCSP, lambda csp: csp)] | None
    ) = Field(
        default=None, description="Validated declared origins for sandbox policy."
    )


class McpAppResource(BaseModel):
    """A single matching MCP Apps HTML resource, decoded for the sandbox.

    HTML is untrusted and must only be rendered by the isolated sandbox. Resource
    metadata describes requests; the host still applies its own sandbox policy.
    """

    uri: Annotated[AnyUrl, UrlConstraints(allowed_schemes=["ui"])] = Field(
        description="The saved invocation's UI resource URI."
    )
    html: str = Field(
        min_length=1, description="Resource text or strictly decoded UTF-8 HTML."
    )
    ui: McpAppResourceUI = Field(
        default_factory=McpAppResourceUI, description="The resource's UI metadata."
    )

    @field_validator("html")
    @classmethod
    def validate_html(cls, value: str) -> str:
        value.encode("utf-8")
        if not value.strip():
            raise ValueError("MCP app HTML must not be empty")
        return value


class NoAuth(BaseModel):
    """No authentication."""

    kind: Literal["none"] = "none"


class BearerAuth(BaseModel):
    """A static bearer token."""

    kind: Literal["bearer"] = "bearer"
    token: SecretStr = Field(min_length=1, max_length=16384, repr=False)


class OAuth(BaseModel):
    """OAuth, authorized by the installing user."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["oauth"] = "oauth"


class McpAuthorizationStatus(BaseModel):
    """The stored grant's status, or null when there is none."""

    status: OAuthConnectionStatus | Literal[None]


class McpBrowserAuthorizationPending(BaseModel):
    """A browser authorization is waiting on the user."""

    status: Literal["pending_browser"] = "pending_browser"


class McpDeviceAuthorizationPending(BaseModel):
    """A device authorization is waiting on the user; poll again after the
    interval."""

    status: Literal["pending_device"] = "pending_device"
    retry_after_seconds: int = Field(ge=1)


type McpAuthorizationResult = Annotated[
    McpAuthorizationStatus
    | McpBrowserAuthorizationPending
    | McpDeviceAuthorizationPending,
    Field(discriminator="status"),
]


type McpNamespace = Annotated[
    str,
    Field(
        pattern=r"^(?:[a-z][a-z0-9_-]{0,63}/)?[a-z][a-z0-9_-]{0,63}$",
        description="Unique installation name, optionally prefixed by a user-chosen domain, such as work/slack. No domain is added automatically.",
    ),
]


class McpNamespaceUpdate(BaseModel):
    namespace: McpNamespace


class McpInstallRequest(BaseModel):
    """What installing an MCP takes: a name, a namespace, an HTTPS endpoint, and
    either an auth choice or the tentacle that supplies it."""

    name: str = Field(min_length=1, max_length=100)
    namespace: McpNamespace
    url: Annotated[HttpsUrl, UrlConstraints(max_length=2083)]
    auth: Annotated[NoAuth | BearerAuth | OAuth, Field(discriminator="kind")] | None = (
        None
    )
    tentacle_id: str | None = Field(
        default=None,
        min_length=1,
        description="Configured tentacle supplying the MCP and its authentication.",
    )

    @model_validator(mode="after")
    def public_endpoint(self) -> Self:
        if self.tentacle_id is not None and self.auth is not None:
            raise ValueError("A tentacle supplies its own authentication")
        if (
            self.url.username
            or self.url.password
            or self.url.query
            or self.url.fragment
        ):
            raise ValueError(
                "MCP endpoints require HTTPS without URL credentials, query, or fragment"
            )
        return self


@sqlalchemy_materia.bless(mcp_models.Mcp)
class Mcp(BaseTransmuter):
    """A user's MCP installation, polymorphic on how it authenticates."""

    model_config = ConfigDict(from_attributes=True)

    id: Annotated[UUID7, Identity] = Field(default_factory=uuid7, frozen=True)
    user_id: UUID7 = Field(frozen=True, exclude=True)
    name: str
    namespace: str
    url: str = Field(frozen=True)
    instructions: str = ""
    tentacle_id: str | None = None
    enabled: bool = True
    created_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))

    @property
    def summary(self) -> McpServerSummary:
        match self:
            case NoAuthMcp() | BearerMcp() | OAuthMcp():
                auth_kind = self.auth_kind
            case _:
                raise TypeError("MCP info requires a concrete authentication type")
        return McpServerSummary(
            id=self.id,
            namespace=self.namespace,
            name=self.name,
            enabled=self.enabled,
            auth_kind=auth_kind,
        )


@sqlalchemy_materia.bless(mcp_models.NoAuthMcp)
class NoAuthMcp(Mcp):
    """An installation that sends no credentials."""

    auth_kind: Literal["none"] = "none"


@sqlalchemy_materia.bless(mcp_models.BearerMcp)
class BearerMcp(Mcp):
    """An installation authenticating with an encrypted bearer token."""

    auth_kind: Literal["bearer"] = "bearer"
    encrypted_token: bytes = Field(min_length=1, exclude=True, repr=False)


@sqlalchemy_materia.bless(mcp_models.OAuthMcp)
class OAuthMcp(Mcp):
    """An installation authenticating with the user's OAuth grant."""

    auth_kind: Literal["oauth"] = "oauth"


class McpTentacleInfo(BaseModel):
    """A configured MCP tentacle as offered for installation."""

    id: str
    name: str
    url: str
    auth_kind: Literal["none", "bearer", "oauth"]


class McpOAuthSummary(BaseModel):
    """An OAuth installation's grant status and the flows it supports."""

    status: (
        OAuthConnectionStatus | Literal["pending_browser", "pending_device", None]
    ) = Field(
        description="Stored grant or live authorization status; null means neither exists."
    )
    flows: list[OAuthFlowKind]


class McpServerSummary(BaseModel):
    """An installation as listed: identity, state and auth kind."""

    id: UUID7
    namespace: str
    name: str
    enabled: bool
    auth_kind: Literal["none", "bearer", "oauth"]
    oauth: McpOAuthSummary | None = None


class McpToolCatalog(BaseModel):
    """The tools and instructions an installation currently serves."""

    instructions: str = Field(description="The selected provider's tool instructions.")
    tools: list[Tool] = Field(description="The selected provider's MCP tool schemas.")

    @cached_property
    def tools_by_name(self) -> dict[str, Tool]:
        """Index this discovery snapshot once; refresh creates a new catalog."""
        return {tool.name: tool for tool in self.tools}


class McpCatalogSnapshot(McpToolCatalog):
    """A complete successful discovery, retained until explicitly replaced."""

    revision: UUID7 = Field(
        default_factory=uuid7, description="Identity of this published snapshot."
    )
    refreshed_at: AwareDatetime = Field(
        description="When this complete catalog was successfully retrieved."
    )
    resources: list[Resource] = Field(
        description="Supported upstream resource descriptors, without resource contents."
    )


class McpCatalogRefreshSuccess(BaseModel):
    """A refresh that retrieved a complete catalog, including an empty one."""

    status: Literal["success"] = "success"
    attempted_at: AwareDatetime = Field(description="When discovery began.")
    completed_at: AwareDatetime = Field(description="When discovery succeeded.")


class McpCatalogRefreshFailure(BaseModel):
    """A failed refresh; an existing snapshot can remain available."""

    status: Literal["failure"] = "failure"
    attempted_at: AwareDatetime = Field(description="When discovery began.")
    completed_at: AwareDatetime = Field(description="When discovery failed.")
    error: str = Field(
        min_length=1,
        description="User-visible failure reason with credentials removed.",
    )


type McpCatalogRefreshResult = Annotated[
    McpCatalogRefreshSuccess | McpCatalogRefreshFailure,
    Field(discriminator="status"),
]


class McpCatalogStatus(BaseModel):
    """Availability and refresh history for one discovery profile."""

    mode: Literal["auto", "legacy"] = Field(
        description="Protocol mode for this profile."
    )
    mcp_app: bool = Field(description="Whether discovery advertises MCP Apps support.")
    available: bool = Field(
        description="A complete snapshot matches the current installation and authorization."
    )
    revision: UUID7 | None = Field(description="Last stored snapshot's identity.")
    refreshed_at: AwareDatetime | None = Field(
        description="When the last stored snapshot was successfully retrieved."
    )
    last_refresh: McpCatalogRefreshResult | None = Field(
        description="Latest recorded refresh outcome; None means no completed attempt."
    )


class McpCatalogSummary(BaseModel):
    """One installation's catalog availability and recorded refresh outcomes."""

    mcp_id: UUID7 = Field(description="Installation owning these catalogs.")
    profiles: list[McpCatalogStatus] = Field(
        min_length=1,
        description="Default discovery profiles and any additional profiles already in use.",
    )

    @computed_field(description="Whether every reported profile has a usable snapshot.")
    @property
    def available(self) -> bool:
        return all(profile.available for profile in self.profiles)

    @computed_field(
        description="Overall recorded refresh outcome, independent of snapshot availability."
    )
    @property
    def status(
        self,
    ) -> Literal[
        "not_refreshed", "incomplete", "success", "partial_failure", "failure"
    ]:
        outcomes = {
            profile.last_refresh.status if profile.last_refresh is not None else None
            for profile in self.profiles
        }
        match "success" in outcomes, "failure" in outcomes, None in outcomes:
            case False, False, True:
                return "not_refreshed"
            case False, True, False:
                return "failure"
            case _, True, _:
                return "partial_failure"
            case _, _, True:
                return "incomplete"
            case _:
                return "success"


@sqlalchemy_materia.bless(McpCatalogModel)
class McpCatalog(BaseTransmuter):
    """Stored discovery state for one installation and client capability profile."""

    model_config = ConfigDict(from_attributes=True)

    id: Annotated[UUID7, Identity] = Field(default_factory=uuid7, frozen=True)
    mcp_id: UUID7 = Field(frozen=True, description="Installation owning this catalog.")
    mode: Literal["auto", "legacy"] = Field(
        frozen=True, description="Protocol mode used for discovery."
    )
    supports_mcp_apps: bool = Field(
        frozen=True, description="Whether discovery advertised MCP Apps support."
    )
    context_key: str = Field(
        min_length=1,
        description="Secret-free installation and authorization fingerprint; changing it requires clearing the snapshot and refresh outcome.",
    )
    snapshot: McpCatalogSnapshot | None = Field(
        default=None,
        description="Last complete successful discovery; None is distinct from an empty catalog.",
    )
    last_refresh: McpCatalogRefreshResult | None = Field(
        default=None,
        description="Latest completed attempt, independent of snapshot availability.",
    )
    version: int = Field(
        default=1, ge=1, description="Database-managed optimistic concurrency version."
    )


type McpVariant = NoAuthMcp | BearerMcp | OAuthMcp
