"""The MCP installations table, polymorphic on how each authenticates."""

from __future__ import annotations

from datetime import UTC, datetime

from arcanus.base import TransmuterProxiedMixin
from pydantic import UUID7
from sqlalchemy import Boolean, ForeignKey, LargeBinary, String, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, declared_attr, mapped_column
from uuid_utils.compat import uuid7

from octomate.models.base import Base, MapperArgs, UTCDateTime


class Mcp(Base, TransmuterProxiedMixin):
    """A user's MCP installation; the polymorphic base keyed on `auth_kind`."""

    __tablename__ = "mcp"
    __table_args__ = (
        UniqueConstraint("user_id", "namespace", name="uq_mcp_owner_namespace"),
    )

    @declared_attr.directive
    def __mapper_args__(cls) -> MapperArgs:
        return {
            "polymorphic_on": "auth_kind",
            "polymorphic_abstract": True,
            "with_polymorphic": "*",
        }

    id: Mapped[UUID7] = mapped_column(Uuid, primary_key=True, default=uuid7)
    user_id: Mapped[UUID7] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String, nullable=False)
    namespace: Mapped[str] = mapped_column(
        String,
        nullable=False,
        comment="Discovery name within the owner's MCPs, optionally qualified by a user-chosen domain.",
    )
    url: Mapped[str] = mapped_column(String, nullable=False)
    instructions: Mapped[str] = mapped_column(
        String,
        nullable=False,
        default="",
        server_default="",
        comment="Tool instructions copied when the MCP is installed.",
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    auth_kind: Mapped[str] = mapped_column(String, nullable=False)
    tentacle_id: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        comment="Tentacle supplying pre-registered app configuration; null for automatic OAuth client registration.",
    )

    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class NoAuthMcp(Mcp):
    """An installation sending no credentials."""

    @declared_attr.directive
    def __mapper_args__(cls) -> MapperArgs:
        return {"polymorphic_identity": "none"}


class BearerMcp(Mcp):
    """An installation holding an encrypted bearer token."""

    @declared_attr.directive
    def __mapper_args__(cls) -> MapperArgs:
        return {"polymorphic_identity": "bearer"}

    encrypted_token: Mapped[bytes] = mapped_column(
        LargeBinary,
        nullable=True,
        comment="Bearer token encrypted with the owner and instance IDs as authenticated context.",
    )


class OAuthMcp(Mcp):
    """An installation authenticating with the user's OAuth grant."""

    @declared_attr.directive
    def __mapper_args__(cls) -> MapperArgs:
        return {"polymorphic_identity": "oauth"}
