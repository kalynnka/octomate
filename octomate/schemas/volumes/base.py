"""Logical volumes: persisted identity, storage location, and content lifecycle."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Annotated, get_args

import anyio
from arcanus import BaseTransmuter, Identity
from pydantic import UUID7, AwareDatetime, ConfigDict, Field
from uuid_utils.compat import uuid7

from octomate.models import volumes as volume_models
from octomate.schemas.base import sqlalchemy_materia
from octomate.schemas.volumes.storage import HostDirectory
from octomate.types.volumes import HabitatUsage, ProtectedPath, VolumeUsage


class UnregisteredProjectError(PermissionError):
    """Project volumes require a registered owner; unregistered senders may chat."""


@sqlalchemy_materia.bless(volume_models.Volume)
class Volume(BaseTransmuter):
    """A logical volume whose identity outlives its local directory.

    Operations change this transmuter directly. The caller's session owns
    persistence, including the storage location. Mounts and active uses remain
    runtime state.
    """

    model_config = ConfigDict(from_attributes=True)

    id: Annotated[UUID7, Identity] = Field(default_factory=uuid7, frozen=True)
    owner_id: UUID7 | None = Field(
        default=None,
        frozen=True,
        description="The registered owner; absent for unregistered or retained service storage.",
    )
    storage: HostDirectory = Field(
        description="Storage location and its resolved runtime handle; only kind and path are persisted."
    )
    usage: VolumeUsage | None = Field(
        default=None,
        frozen=True,
        description="Application use or the provider that owns this habitat profile.",
    )
    protected_paths: list[ProtectedPath] = Field(
        default_factory=list,
        description="Home-relative paths that remain protected after the declaring agent is removed.",
    )
    ephemeral: bool = Field(
        default=False,
        description="Whether contents are discarded after the last active use; the logical identity remains.",
    )
    thread_id: UUID7 | None = Field(
        default=None,
        frozen=True,
        description="The thread using this working volume; absent for other uses.",
    )
    created_at: AwareDatetime = Field(
        default_factory=lambda: datetime.now(UTC),
        frozen=True,
        description="When the logical volume was registered.",
    )
    last_used_at: AwareDatetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="When the application last acquired this volume.",
    )

    @asynccontextmanager
    async def __call__(self) -> AsyncGenerator[Path]:
        """Prepare the directory and retain or release its contents on exit."""
        async with self.storage.acquire(ephemeral=self.ephemeral) as path:
            await anyio.Path(path).mkdir(parents=True, exist_ok=True)
            yield path

    @property
    def is_profile(self) -> bool:
        return self.usage in get_args(HabitatUsage)

    @property
    def path(self) -> Path:
        """Where the contents are on the host; a harness may see them elsewhere."""
        return self.storage.path

    def directory(self, thread_id: UUID7 | None, *, worktree: bool = False) -> Path:
        """The subtree visible to this thread, relative to the volume root."""
        if thread_id is None and (worktree or self.usage in ("tmp", "attachments")):
            raise ValueError("A thread is required for this volume directory")
        if self.usage in ("tmp", "attachments"):
            return Path(str(thread_id))
        return Path(".worktrees") / str(thread_id) if worktree else Path(".")

    def mount(
        self, root: PurePosixPath, thread_id: UUID7 | None, *, worktree: bool = False
    ) -> VolumeMount:
        directory = PurePosixPath(self.directory(thread_id, worktree=worktree))
        return VolumeMount(volume=self, root=root / directory, directory=directory)

    def touch(self) -> None:
        """Record application use; the caller commits it with the owning session."""
        self.last_used_at = datetime.now(UTC)


@dataclass(frozen=True, kw_only=True)
class VolumeMount:
    """Translate paths lexically. The filesystem must still check symlink targets."""

    volume: Volume
    root: PurePosixPath  # Absolute path visible inside the habitat.
    directory: PurePosixPath  # Mounted subtree relative to the volume root.

    def __post_init__(self) -> None:
        if not self.root.is_absolute() or self.directory.is_absolute():
            raise ValueError(
                "A mount requires an absolute root and a relative directory"
            )
        for path in (self.root, self.directory):
            if ".." in path.parts or "\x00" in str(path):
                raise ValueError("Invalid volume mount path")

    @staticmethod
    def suffix(path: PurePosixPath, base: PurePosixPath) -> PurePosixPath:
        if ".." in path.parts or "\x00" in str(path) or not path.is_relative_to(base):
            raise PermissionError("Path is outside the mounted directory")
        return path.relative_to(base)

    def resolve(self, path: PurePosixPath) -> PurePosixPath:
        """Translate a volume-relative path to an absolute habitat path."""
        return self.root / self.suffix(path, self.directory)

    def relative(self, path: PurePosixPath) -> PurePosixPath:
        """Translate an absolute habitat path to a volume-relative path."""
        return self.directory / self.suffix(path, self.root)
