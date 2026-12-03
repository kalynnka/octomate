"""A run's volume composition, independent of persisted volume identities."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import UUID7

from octomate.schemas.project import Project
from octomate.schemas.volumes import Volume


@dataclass(frozen=True, kw_only=True)
class Workspace:
    """Volumes used together for a run; entry owns their combined lifetime.

    Volumes supply their own storage. This context prepares storage only;
    making those paths accessible belongs to the habitat provider.
    """

    thread_id: UUID7

    project: Project | None = None
    additional_projects: list[Project] = field(default_factory=list)

    volume: Volume  # The harness's working directory.
    additional_volumes: list[Volume] = field(default_factory=list)

    cache: Volume | None = None  # The registered owner's package cache.
    home: Volume | None = None  # The registered owner's persistent agent home.

    def __post_init__(self) -> None:
        if self.additional_projects and self.project is None:
            raise ValueError("Additional projects require a primary project")
        for volume in self.volumes:
            if volume.owner_id != self.owner_id:
                raise ValueError("Workspace volume owners do not match")

    @property
    def volumes(self) -> list[Volume]:
        """The volumes present, in the order a run enters them."""
        return [
            self.volume,
            *self.additional_volumes,
            *(volume for volume in (self.cache, self.home) if volume is not None),
        ]

    @property
    def projects(self) -> list[Project]:
        """Selected projects, with the primary first."""
        return [self.project, *self.additional_projects] if self.project else []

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
                await resources.enter_async_context(volume())
            yield self
