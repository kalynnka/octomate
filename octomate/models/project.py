"""The projects table."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from arcanus.base import TransmuterProxiedMixin
from pydantic import UUID7
from sqlalchemy import (
    JSON,
    Boolean,
    ForeignKey,
    String,
    UniqueConstraint,
    Uuid,
    true,
)
from sqlalchemy.orm import Mapped, declared_attr, mapped_column, relationship
from uuid_utils.compat import uuid7

from octomate.models.base import Base, MapperArgs, PathString

if TYPE_CHECKING:
    from octomate.models.volumes import GitVolume


class Project(Base, TransmuterProxiedMixin):
    """A code location owned by one registered user."""

    __tablename__ = "projects"
    # Named, so the constraint alembic generates carries the name it can drop again.
    __table_args__ = (
        UniqueConstraint("root", name="uq_projects_root"),
        UniqueConstraint("owner_id", "name", name="uq_projects_owner_name"),
        UniqueConstraint("volume_id", name="uq_projects_volume_id"),
    )

    @declared_attr.directive
    def __mapper_args__(cls) -> MapperArgs:
        return {
            "polymorphic_on": "kind",
            "polymorphic_identity": "project",
            "with_polymorphic": "*",
        }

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
        comment="The project's canonical Git storage, independent of thread working volumes.",
    )
    volume: Mapped[GitVolume] = relationship(
        "GitVolume", foreign_keys=[volume_id], lazy="joined"
    )
    name: Mapped[str] = mapped_column(
        String,
        nullable=False,
        comment="Project name, unique within its owner.",
    )
    root: Mapped[Path] = mapped_column(
        PathString,
        nullable=False,
        comment=(
            "The directory this project is, as an absolute local path. The identity: "
            "one project per root, and a root that has since been deleted keeps its "
            "row, because the runs recorded under it still name it."
        ),
    )
    # No `PathString` here: pydantic serializes a `Path` to its string natively, so the
    # engine's JSON serializer stores text, and the transmuter validates it back.
    extra_roots: Mapped[list[Path]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
        comment="Further directories that are also this project, as absolute paths.",
    )
    kind: Mapped[str] = mapped_column(
        String,
        nullable=False,
        comment="Project source: a local directory or a GitHub repository. Both use local Git volumes.",
    )
    description: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        comment="What this project is.",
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


class GithubProject(Project):
    """A locally Git-tracked project connected to a GitHub repository."""

    @declared_attr.directive
    def __mapper_args__(cls) -> MapperArgs:
        return {"polymorphic_identity": "github"}

    remote_url: Mapped[str] = mapped_column(
        String,
        nullable=True,
        comment="The GitHub repository URL; present only for GitHub projects.",
    )
    mcp_id: Mapped[UUID7 | None] = mapped_column(
        Uuid,
        ForeignKey("mcp.id", name="fk_projects_mcp_id_mcp", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="The owner's selected GitHub MCP installation; null when no connection is selected or the installation was removed.",
    )
