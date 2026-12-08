"""Agent deliverables with identities and ownership independent of chat history."""

from datetime import UTC, datetime
from typing import ClassVar

from arcanus.base import TransmuterProxiedMixin
from pydantic import UUID7, JsonValue
from sqlalchemy import JSON, ForeignKey, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship
from uuid_utils.compat import uuid7

from octomate.models.base import Base, MapperArgs, UTCDateTime
from octomate.models.files import Html


class Artifact(Base, TransmuterProxiedMixin):
    """An owned deliverable, polymorphic on the content its viewer loads."""

    __tablename__ = "artifacts"
    __mapper_args__: ClassVar[MapperArgs] = {  # type: ignore[ty:incompatible-attribute-override]
        "polymorphic_on": "kind",
        "polymorphic_abstract": True,
        "with_polymorphic": "*",
    }

    id: Mapped[UUID7] = mapped_column(Uuid, primary_key=True, default=uuid7)
    owner_id: Mapped[UUID7] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
        comment="Registered owner, independent of the threads referencing this artifact.",
    )
    kind: Mapped[str] = mapped_column(
        String,
        nullable=False,
        comment="Content variant determining the artifact viewer.",
    )
    title: Mapped[str] = mapped_column(
        String,
        nullable=False,
        comment="Display title, editable without changing artifact identity.",
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(UTC),
        comment="When this artifact was recorded, in UTC.",
    )


class McpAppArtifact(Artifact):
    """An MCP app restored from its saved invocation and authorized UI resource."""

    __mapper_args__: ClassVar[MapperArgs] = {"polymorphic_identity": "mcp_app"}

    source: Mapped[JsonValue] = mapped_column(
        JSON,
        nullable=True,
        comment="MCP app content source: original installation identity and namespace, "
        "or an owned captured HTML file and resource UI metadata.",
    )
    invocation: Mapped[JsonValue] = mapped_column(
        JSON,
        nullable=True,
        comment=(
            "MCP app invocation: provider name, available tool declaration, "
            "UI resource URI, arguments, and complete result. Retained after uninstall."
        ),
    )


class FileArtifact(Artifact):
    """A stored file or image snapshot independent of its upload source."""

    __mapper_args__: ClassVar[MapperArgs] = {"polymorphic_identity": "file"}

    file_id: Mapped[UUID7] = mapped_column(
        Uuid,
        ForeignKey("files.id", name="fk_artifacts_file_id_files", ondelete="RESTRICT"),
        nullable=True,
        comment="Owned stored snapshot; replacement changes the file without changing artifact identity.",
    )


class HtmlArtifact(Artifact):
    """A captured HTML visualization independent of its source file."""

    __mapper_args__: ClassVar[MapperArgs] = {"polymorphic_identity": "html"}

    mode: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        comment="Captured visualization layout hint; wide requests more inline space, null uses the default width.",
    )
    file_id: Mapped[UUID7] = mapped_column(nullable=True, use_existing_column=True)
    file: Mapped[Html] = relationship("Html", lazy="selectin")


class DeletedArtifact(Artifact):
    """Retain identity and ledger references after removing artifact content."""

    __mapper_args__: ClassVar[MapperArgs] = {"polymorphic_identity": "deleted"}

    deleted_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=True,
        comment="When content was removed and the artifact became a tombstone, in UTC.",
    )
