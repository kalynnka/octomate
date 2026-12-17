"""The projects table."""

from __future__ import annotations

from typing import TYPE_CHECKING

from arcanus.base import TransmuterProxiedMixin
from pydantic import UUID7
from sqlalchemy import (
    Boolean,
    ForeignKey,
    String,
    UniqueConstraint,
    Uuid,
    false,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from uuid_utils.compat import uuid7

from octomate.models.base import Base

if TYPE_CHECKING:
    from octomate.models.volumes import Volume


class Project(Base, TransmuterProxiedMixin):
    """A code location owned by one registered user."""

    __tablename__ = "projects"
    # Named, so the constraint alembic generates carries the name it can drop again.
    __table_args__ = (
        UniqueConstraint("owner_id", "name", name="uq_projects_owner_name"),
        UniqueConstraint("volume_id", name="uq_projects_volume_id"),
    )

    id: Mapped[UUID7] = mapped_column(Uuid, primary_key=True, default=uuid7)
    owner_id: Mapped[UUID7] = mapped_column(
        Uuid,
        ForeignKey("users.id", name="fk_projects_owner_id_users", ondelete="RESTRICT"),
        nullable=False,
        index=True,
        comment="The registered user who owns this project.",
    )
    volume_id: Mapped[UUID7] = mapped_column(
        Uuid,
        ForeignKey(
            "volumes.id",
            name="fk_projects_volume_id_volumes",
            ondelete="RESTRICT",
            use_alter=True,
        ),
        nullable=False,
        comment="The project's persistent storage, independent of thread working volumes.",
    )
    volume: Mapped[Volume] = relationship(
        "Volume", foreign_keys=[volume_id], lazy="joined"
    )
    name: Mapped[str] = mapped_column(
        String,
        nullable=False,
        comment="Project name, unique within its owner.",
    )
    description: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        comment="What this project is.",
    )
    habitat: Mapped[str | None] = mapped_column(
        String(48),
        comment="Named project execution habitat. Null keeps the agent default.",
    )
    keep_alive: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
        comment="Retain this project's runtime after its last active thread disconnects.",
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=true(),
        comment=(
            "Whether this project is available for new work. Disabled projects retain "
            "their identities and existing thread bindings."
        ),
    )
