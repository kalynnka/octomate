"""Persisted MCP catalogs, isolated by installation and discovery profile."""

from __future__ import annotations

from typing import Literal

from arcanus.base import TransmuterProxiedMixin
from pydantic import UUID7, JsonValue
from sqlalchemy import (
    JSON,
    Boolean,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, declared_attr, mapped_column
from uuid_utils.compat import uuid7

from octomate.models.base import Base, MapperArgs


class McpCatalog(Base, TransmuterProxiedMixin):
    """An installation's published catalog and latest refresh outcome per profile."""

    __tablename__ = "mcp_catalogs"
    __table_args__ = (
        UniqueConstraint(
            "mcp_id", "mode", "supports_mcp_apps", name="uq_mcp_catalog_profile"
        ),
    )

    id: Mapped[UUID7] = mapped_column(Uuid, primary_key=True, default=uuid7)
    mcp_id: Mapped[UUID7] = mapped_column(
        Uuid,
        ForeignKey("mcp.id", ondelete="CASCADE"),
        nullable=False,
        comment="Installation owning this catalog; credentials are never shared by URL.",
    )
    mode: Mapped[Literal["auto", "legacy"]] = mapped_column(
        String, nullable=False, comment="Protocol mode used to discover this catalog."
    )
    supports_mcp_apps: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        comment="Whether discovery advertised MCP Apps support to the upstream.",
    )
    context_key: Mapped[str] = mapped_column(
        String,
        nullable=False,
        comment="Secret-free fingerprint of the installation and authorization context.",
    )
    snapshot: Mapped[JsonValue] = mapped_column(
        JSON(none_as_null=True),
        nullable=True,
        comment="Complete published catalog with revision and refresh time; NULL means never prepared.",
    )
    last_refresh: Mapped[JsonValue] = mapped_column(
        JSON(none_as_null=True),
        nullable=True,
        comment="Latest completed refresh attempt and outcome, independent of the last good snapshot.",
    )
    version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        comment="Optimistic concurrency version preventing stale catalog state writes.",
    )

    @declared_attr.directive
    def __mapper_args__(cls) -> MapperArgs:
        return {"version_id_col": cls.version}
