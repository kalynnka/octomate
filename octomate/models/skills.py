"""User-owned skill snapshots and their stored files."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from arcanus.base import TransmuterProxiedMixin
from pydantic import UUID7, JsonValue
from sqlalchemy import (
    JSON,
    ForeignKey,
    ForeignKeyConstraint,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.ext.associationproxy import AssociationProxy, association_proxy
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.orm.collections import attribute_keyed_dict
from uuid_utils.compat import uuid7

from octomate.models.base import Base, UTCDateTime

if TYPE_CHECKING:
    from octomate.models.files import File


class SkillPack(Base, TransmuterProxiedMixin):
    """An owned installation grouping one or more skill snapshots."""

    __tablename__ = "skill_packs"
    __table_args__ = (UniqueConstraint("id", "owner_id"),)

    id: Mapped[UUID7] = mapped_column(Uuid, primary_key=True, default=uuid7)
    owner_id: Mapped[UUID7] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
        comment="Registered user who installed and may manage this pack.",
    )
    name: Mapped[str] = mapped_column(
        String, nullable=False, comment="Display name of this installed skill pack."
    )
    description: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        comment="Published description captured when this skill pack was installed.",
    )
    source: Mapped[JsonValue | None] = mapped_column(
        JSON,
        nullable=True,
        comment="Typed installation source; unknown for installations predating packs.",
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(UTC),
        comment="When this skill pack was installed, in UTC.",
    )

    skills: Mapped[list[Skill]] = relationship(
        "Skill", cascade="all, delete-orphan", lazy="selectin", order_by="Skill.id"
    )


class Skill(Base, TransmuterProxiedMixin):
    """One installed snapshot; its identity and file contents remain stable."""

    __tablename__ = "skills"
    __table_args__ = (
        ForeignKeyConstraint(
            ["pack_id", "owner_id"],
            ["skill_packs.id", "skill_packs.owner_id"],
            name="fk_skills_pack_owner",
            ondelete="CASCADE",
        ),
    )

    id: Mapped[UUID7] = mapped_column(Uuid, primary_key=True, default=uuid7)
    pack_id: Mapped[UUID7] = mapped_column(
        Uuid,
        nullable=False,
        index=True,
        comment="Installation pack containing this skill, with the same owner.",
    )
    owner_id: Mapped[UUID7] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
        comment="Registered user who installed and may read this skill.",
    )
    manifest: Mapped[JsonValue] = mapped_column(
        JSON,
        nullable=False,
        comment="Validated skill frontmatter and file digests and sizes at installation.",
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(UTC),
        comment="When this skill snapshot was installed, in UTC.",
    )

    file_links: Mapped[dict[str, SkillFile]] = relationship(
        "SkillFile",
        collection_class=attribute_keyed_dict("path"),
        cascade="all, delete-orphan",
        lazy="selectin",
    )
    files: AssociationProxy[dict[str, File]] = association_proxy(
        "file_links", "file", creator=lambda path, file: SkillFile(path=path, file=file)
    )


class SkillFile(Base):
    """A manifest path linked to a file owned by the installing user."""

    __tablename__ = "skill_files"

    skill_id: Mapped[UUID7] = mapped_column(
        Uuid, ForeignKey("skills.id", ondelete="CASCADE"), primary_key=True
    )
    path: Mapped[str] = mapped_column(
        String,
        primary_key=True,
        comment="Validated relative path within the skill, including SKILL.md.",
    )
    file_id: Mapped[UUID7] = mapped_column(
        Uuid,
        ForeignKey("files.id", ondelete="RESTRICT"),
        nullable=False,
        unique=True,
        comment="Stored file created for this skill snapshot and its owner.",
    )

    file: Mapped[File] = relationship("File", lazy="joined")
