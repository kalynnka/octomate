"""Persisted logical volume identities, application associations and retention."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import get_args

from arcanus.base import TransmuterProxiedMixin
from pydantic import UUID7, JsonValue
from sqlalchemy import (
    JSON,
    Boolean,
    ForeignKey,
    Index,
    String,
    Uuid,
    column,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column
from uuid_utils.compat import uuid7

from octomate.models.base import Base, UTCDateTime
from octomate.types.volumes import HabitatUsage, VolumeUsage


class Volume(Base, TransmuterProxiedMixin):
    """A persistent storage identity, independent of its contents."""

    __tablename__ = "volumes"
    __table_args__ = (
        Index(
            "uq_volumes_owner_slot",
            "owner_id",
            "usage",
            unique=True,
            sqlite_where=column("usage").in_(
                (
                    "memory",
                    "environments",
                    "attachments",
                    "tmp",
                    *get_args(HabitatUsage),
                )
            ),
        ),
        Index(
            "uq_volumes_chat_tree",
            "owner_id",
            "thread_id",
            unique=True,
            sqlite_where=text("usage = 'tree'"),
        ),
    )

    id: Mapped[UUID7] = mapped_column(Uuid, primary_key=True, default=uuid7)
    owner_id: Mapped[UUID7 | None] = mapped_column(
        Uuid,
        ForeignKey("users.id", name="fk_volumes_owner_id_users", ondelete="RESTRICT"),
        nullable=True,
        index=True,
        comment="The registered owner; absent for unregistered or retained service storage.",
    )
    storage: Mapped[JsonValue] = mapped_column(
        JSON,
        nullable=False,
        comment="Storage description: kind and storage location, excluding runtime locks, active uses and habitat destinations.",
    )
    usage: Mapped[VolumeUsage | None] = mapped_column(
        String,
        nullable=True,
        comment="Optional application use: temporary chat directory, user memory, dependency environments, attachment copies, temporary files or agent home.",
    )
    protected_paths: Mapped[list[str]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
        server_default="[]",
        comment="Home-relative paths retained for sandbox protection after the declaring agent is removed.",
    )
    ephemeral: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        comment="Whether contents are discarded after the last active use; the logical identity remains.",
    )
    thread_id: Mapped[UUID7 | None] = mapped_column(
        Uuid,
        ForeignKey(
            "threads.id", name="fk_volumes_thread_id_threads", ondelete="RESTRICT"
        ),
        nullable=True,
        index=True,
        comment="The thread using this working volume; absent for other uses.",
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(UTC),
        comment="When the logical volume was registered.",
    )
    last_used_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(UTC),
        comment="When the application last acquired this volume.",
    )
