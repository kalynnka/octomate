"""Metadata for files whose contents live in a storage provider."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from arcanus.base import TransmuterProxiedMixin
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Index,
    String,
    Uuid,
    case,
)
from sqlalchemy.orm import (
    Mapped,
    column_property,
    declared_attr,
    mapped_column,
    relationship,
)
from uuid_utils.compat import uuid7

from octomate.models.base import Base, MapperArgs, UTCDateTime
from octomate.types.files import FileProviderName

if TYPE_CHECKING:
    from octomate.models.user import User


class File(Base, TransmuterProxiedMixin):
    """One stored file, identified independently of its name and backend."""

    __tablename__ = "files"
    __table_args__ = (
        Index("ix_files_provider_key", "provider", "key"),
        Index("ix_files_owner_provider_sha256", "owner_id", "provider", "sha256"),
        CheckConstraint("size >= 0", name="ck_files_size_nonnegative"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid7)
    owner_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid,
        ForeignKey("users.id", name="fk_files_owner_id_users", ondelete="RESTRICT"),
        nullable=True,
        index=True,
        comment="Registered owner; NULL for unowned service files.",
    )
    thumbnail_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid,
        ForeignKey("files.id", name="fk_files_thumbnail_id_files", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="Stored thumbnail for this file, when available.",
    )
    name: Mapped[str] = mapped_column(
        String,
        nullable=False,
        comment="Filename including its extension, without directories.",
    )
    media_type: Mapped[str] = mapped_column(
        String, nullable=False, comment="MIME type identifying the file subtype."
    )
    size: Mapped[int] = mapped_column(
        BigInteger, nullable=False, comment="Size of the stored content in bytes."
    )
    sha256: Mapped[str | None] = mapped_column(
        String(64),
        comment="Content digest for sharing an upload within its owner's storage.",
    )
    compressed_size: Mapped[int | None] = mapped_column(
        BigInteger,
        comment="Byte length of the Zstandard frames in storage. NULL for uncompressed files.",
    )
    provider: Mapped[FileProviderName] = mapped_column(
        String,
        nullable=False,
        comment="Stable deployment name of the storage provider.",
    )
    key: Mapped[str] = mapped_column(
        String,
        nullable=False,
        comment="Opaque content key within the storage provider.",
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(UTC),
        comment="When this file was created, in UTC.",
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime,
        comment="When an unreferenced file becomes eligible for cleanup, in UTC. NULL keeps the file indefinitely.",
    )

    owner: Mapped[User | None] = relationship("User", lazy="raise")
    thumbnail: Mapped[Webp | None] = relationship(
        "Webp", remote_side="File.id", lazy="raise"
    )

    @declared_attr.directive
    @classmethod
    def __mapper_args__(cls) -> MapperArgs:
        return {
            "polymorphic_on": "mime_kind",
            # Arcanus needs a named mapped discriminator to restore schema subtypes.
            "properties": {
                "mime_kind": column_property(
                    case(
                        (
                            cls.media_type.in_(
                                (
                                    "application/octet-stream",
                                    "text/plain",
                                    "text/markdown",
                                    "text/html",
                                    "application/json",
                                    "application/jsonl",
                                    "image/gif",
                                    "image/png",
                                    "image/jpeg",
                                    "image/webp",
                                )
                            ),
                            cls.media_type,
                        ),
                        else_="file",
                    )
                ),
            },
            "polymorphic_identity": "file",
        }


class Binary(File):
    """Unclassified binary content."""

    @declared_attr.directive
    def __mapper_args__(cls) -> MapperArgs:
        return {"polymorphic_identity": "application/octet-stream"}


class Text(File):
    """A plain text file."""

    @declared_attr.directive
    def __mapper_args__(cls) -> MapperArgs:
        return {"polymorphic_identity": "text/plain"}


class Markdown(File):
    """A Markdown document."""

    @declared_attr.directive
    def __mapper_args__(cls) -> MapperArgs:
        return {"polymorphic_identity": "text/markdown"}


class Html(File):
    """An HTML document."""

    @declared_attr.directive
    def __mapper_args__(cls) -> MapperArgs:
        return {"polymorphic_identity": "text/html"}


class Json(File):
    """A JSON document."""

    @declared_attr.directive
    def __mapper_args__(cls) -> MapperArgs:
        return {"polymorphic_identity": "application/json"}


class Jsonl(File):
    """A file of newline-separated JSON records."""

    @declared_attr.directive
    def __mapper_args__(cls) -> MapperArgs:
        return {"polymorphic_identity": "application/jsonl"}


class Image(File):
    """The queryable parent of supported image formats."""

    @declared_attr.directive
    def __mapper_args__(cls) -> MapperArgs:
        return {"polymorphic_abstract": True}


class Gif(Image):
    """A GIF image."""

    @declared_attr.directive
    def __mapper_args__(cls) -> MapperArgs:
        return {"polymorphic_identity": "image/gif"}


class Png(Image):
    """A PNG image."""

    @declared_attr.directive
    def __mapper_args__(cls) -> MapperArgs:
        return {"polymorphic_identity": "image/png"}


class Jpeg(Image):
    """A JPEG image, including files with a .jpg extension."""

    @declared_attr.directive
    def __mapper_args__(cls) -> MapperArgs:
        return {"polymorphic_identity": "image/jpeg"}


class Webp(Image):
    """A WebP image."""

    @declared_attr.directive
    def __mapper_args__(cls) -> MapperArgs:
        return {"polymorphic_identity": "image/webp"}
