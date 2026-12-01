"""A run's volume composition, independent of persisted volume identities."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import UUID7

from octomate.config.mirrors import GitIdentity
from octomate.schemas.project import Project
from octomate.schemas.volumes import GitVolume, Volume


@dataclass(frozen=True, kw_only=True)
class Workspace:
    """Volumes used together for a run; entry owns their combined lifetime.

    Volumes supply their own storage. This context prepares storage only;
    making those paths accessible belongs to the habitat provider.
    """

    thread_id: UUID7
    identity: GitIdentity | None = None  # Identity used when checkpointing Git volumes.

    project: Project | None = None
    volume: Volume  # The harness's working directory.
    cache: Volume | None = None  # The registered owner's package cache.
    config: Volume | None = None  # The registered owner's agent configuration.
    additional_projects: list[Project] = field(default_factory=list)
    additional_checkouts: list[GitVolume] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.additional_projects and self.project is None:
            raise ValueError("Additional projects require a primary project")
        for volume in self.volumes:
            if volume.usage == "mirror":
                raise ValueError(
                    "Host mirrors cannot be included in an agent workspace"
                )
            if volume.owner_id != self.owner_id:
                raise ValueError("Workspace volume owners do not match")

    @property
    def volumes(self) -> list[Volume]:
        """The volumes present, in the order a run enters them."""
        return [
            self.volume,
            *self.additional_checkouts,
            *(volume for volume in (self.cache, self.config) if volume is not None),
        ]

    @property
    def projects(self) -> list[Project]:
        """Selected projects, with the primary first."""
        return [self.project, *self.additional_projects] if self.project else []

    @property
    def project_trees(self) -> list[GitVolume]:
        """Project working trees, with the primary first."""
        if self.project is None:
            return []
        if not isinstance(self.volume, GitVolume):
            raise ValueError("A project requires a Git working volume")
        return [self.volume, *self.additional_checkouts]

    @property
    def owner_id(self) -> UUID7 | None:
        return self.volume.owner_id

    @property
    def path(self) -> Path:
        """The working directory on the host."""
        return self.volume.path

    @asynccontextmanager
    async def __call__(self) -> AsyncGenerator[Workspace]:
        """Prepare all entries and unwind them in reverse order, including on failure."""
        async with AsyncExitStack() as resources:
            for volume in self.volumes:
                if isinstance(volume, GitVolume):
                    await resources.enter_async_context(volume(identity=self.identity))
                else:
                    await resources.enter_async_context(volume())
            yield self
