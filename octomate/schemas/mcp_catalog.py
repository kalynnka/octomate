"""Catalog snapshots and refresh outcomes retained independently of connections."""

from __future__ import annotations

from typing import Annotated, Literal

from arcanus import BaseTransmuter, Identity
from mcp.types import Resource
from pydantic import UUID7, AwareDatetime, BaseModel, ConfigDict, Field
from uuid_utils.compat import uuid7

from octomate.models.mcp_catalog import McpCatalog as McpCatalogModel
from octomate.schemas.base import sqlalchemy_materia
from octomate.schemas.mcp import McpToolCatalog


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
