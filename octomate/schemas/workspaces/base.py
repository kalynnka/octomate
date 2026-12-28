"""A run's volume composition, independent of persisted volume identities."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path, PurePosixPath

from pydantic import UUID7

from octomate.habitat.base import Habitat, ManagedHabitat
from octomate.habitat.reh.filesystem import RemoteFileSystem
from octomate.schemas.project import Project
from octomate.schemas.segments import HabitatFileData
from octomate.schemas.volumes import Volume, VolumeMount
from octomate.schemas.workspaces.filesystem import WorkspaceFileSystem


@dataclass(frozen=True, kw_only=True)
class WorkspaceVolumes:
    """Volumes used together for a run; entry owns their combined lifetime.

    Volumes supply their own storage. This context prepares storage only;
    making those paths accessible belongs to the habitat provider.
    """

    thread_id: UUID7 | None  # Project browsing has no thread or checkout.

    project: Project | None = None
    additional_projects: list[Project] = field(default_factory=list)

    volume: Volume  # Storage containing the primary working directory.
    additional_volumes: list[Volume] = field(default_factory=list)
    worktree: bool = False  # Use a thread checkout within each project volume.

    environments: Volume | None = (
        None  # The registered owner's dependency environments.
    )
    attachments: Volume | None = (
        None  # The registered owner's thread attachment copies.
    )
    tmp: Volume | None = None  # Owner storage for thread-scoped temporary files.
    home: Volume | None = None  # The registered owner's persistent agent home.

    def __post_init__(self) -> None:
        if self.thread_id is None and (
            self.project is None or self.worktree or self.additional_projects
        ):
            raise ValueError(
                "A standalone workspace requires one project without a worktree"
            )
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
            *(
                volume
                for volume in (self.environments, self.attachments, self.tmp, self.home)
                if volume is not None
            ),
        ]

    @property
    def projects(self) -> list[Project]:
        """Selected projects, with the primary first."""
        return [self.project, *self.additional_projects] if self.project else []

    @property
    def owner_id(self) -> UUID7 | None:
        return self.volume.owner_id

    @property
    def directory(self) -> Path:
        """The working directory relative to each selected project volume."""
        return Path(".worktrees") / str(self.thread_id) if self.worktree else Path(".")

    @property
    def path(self) -> Path:
        """The working directory on the host."""
        return self.volume.path / self.directory

    @asynccontextmanager
    async def __call__(self) -> AsyncGenerator[WorkspaceVolumes]:
        """Prepare all entries and unwind them in reverse order, including on failure."""
        async with AsyncExitStack() as resources:
            for volume in self.volumes:
                await resources.enter_async_context(volume())
            yield self


@dataclass(frozen=True, kw_only=True)
class Workspace(WorkspaceVolumes):
    """Volumes exposed through a single prepared habitat."""

    habitat: Habitat = field(repr=False)

    def __post_init__(self) -> None:
        super().__post_init__()
        if not isinstance(self.habitat, Habitat):
            raise TypeError("A workspace requires a habitat")
        if isinstance(self.habitat, ManagedHabitat):
            if self.owner_id is None:
                raise ValueError("Habitat execution requires a registered user")
            if self.habitat.user_id != self.owner_id:
                raise PermissionError("Habitat and workspace owners do not match")

    @classmethod
    def from_volumes(cls, volumes: WorkspaceVolumes, habitat: Habitat) -> Workspace:
        return cls(
            habitat=habitat,
            thread_id=volumes.thread_id,
            project=volumes.project,
            additional_projects=volumes.additional_projects,
            volume=volumes.volume,
            additional_volumes=volumes.additional_volumes,
            worktree=volumes.worktree,
            environments=volumes.environments,
            attachments=volumes.attachments,
            tmp=volumes.tmp,
            home=volumes.home,
        )

    @cached_property
    def mounts(self) -> dict[UUID7, VolumeMount]:
        """Index the selected checkouts and thread copies by volume ID."""
        directory = PurePosixPath(self.directory)
        mounts = {
            volume.id: VolumeMount(
                volume=volume,
                root=PurePosixPath(self.habitat.path(volume)) / directory,
                directory=directory,
            )
            for volume in (self.volume, *self.additional_volumes)
        }
        if self.thread_id is None:
            return mounts
        thread = PurePosixPath(str(self.thread_id))
        for volume, root in (
            (self.attachments, self.habitat.mounts["attachments"]),
            (self.tmp, self.habitat.mounts.get("tmp")),
        ):
            if volume is not None and root is not None:
                mounts[volume.id] = VolumeMount(
                    volume=volume, root=root / thread, directory=thread
                )
        return mounts

    @cached_property
    def mounts_by_root(self) -> dict[PurePosixPath, VolumeMount | None]:
        roots: dict[PurePosixPath, VolumeMount | None] = {}
        for mount in self.mounts.values():
            roots[mount.root] = None if mount.root in roots else mount
        return roots

    def reference(self, path: str) -> HabitatFileData:
        """Find the innermost mount. Duplicate roots are ambiguous."""
        if self.thread_id is None or self.owner_id is None:
            raise PermissionError("A file requires its owning thread's workspace")
        target = self.mounts[self.volume.id].root / path
        root = target
        while root not in self.mounts_by_root:
            if root == root.parent:
                raise PermissionError("File is outside the selected workspace")
            root = root.parent
        mount = self.mounts_by_root[root]
        if mount is None:
            raise PermissionError("File matches multiple volumes at the same root")
        return HabitatFileData(
            thread_id=self.thread_id,
            volume_id=mount.volume.id,
            relative_path=mount.relative(target),
        )

    async def filesystem(self) -> WorkspaceFileSystem:
        """Expose only selected working volumes through the filesystem channel."""
        roots = {
            volume.id: str(self.mounts[volume.id].root)
            for volume in [self.volume, *self.additional_volumes]
        }
        backend = RemoteFileSystem(await self.habitat.rpc())
        return WorkspaceFileSystem(
            self.habitat,
            backend,
            roots,
            max_message_bytes=self.habitat.config.rpc_max_message_bytes,
            worktree=self.worktree,
        )
