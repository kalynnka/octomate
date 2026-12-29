"""A run's volume composition, independent of persisted volume identities."""

from __future__ import annotations

import mimetypes
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path, PurePosixPath

from anyio import CancelScope
from pydantic import UUID7
from uuid_utils.compat import uuid7

from octomate.habitat.base import Habitat, ManagedHabitat
from octomate.habitat.reh.filesystem import RemoteFileSystem
from octomate.schemas.files import (
    FileVariant,
    MaterializedFile,
    OutboundAttachment,
    validate_writable_filename,
)
from octomate.schemas.project import Project
from octomate.schemas.segments import HabitatFileData
from octomate.schemas.volumes import Volume, VolumeMount
from octomate.schemas.workspaces.filesystem import WorkspaceFileSystem
from octomate.utils import prefetch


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
        return self.volume.directory(self.thread_id, worktree=self.worktree)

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


@dataclass(frozen=True)
class Workspace:
    """Volumes exposed through a single prepared habitat."""

    storage: WorkspaceVolumes
    habitat: Habitat = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.habitat, Habitat):
            raise TypeError("A workspace requires a habitat")
        if isinstance(self.habitat, ManagedHabitat):
            if self.storage.owner_id is None:
                raise ValueError("Habitat execution requires a registered user")
            if self.habitat.user_id != self.storage.owner_id:
                raise PermissionError("Habitat and workspace owners do not match")

    @cached_property
    def mounts(self) -> dict[UUID7, VolumeMount]:
        """Index the selected checkouts and thread copies by volume ID."""
        mounts = {
            volume.id: volume.mount(
                PurePosixPath(self.habitat.path(volume)),
                self.storage.thread_id,
                worktree=self.storage.worktree,
            )
            for volume in (self.storage.volume, *self.storage.additional_volumes)
        }
        if self.storage.thread_id is None:
            return mounts
        for volume, root in (
            (self.storage.attachments, self.habitat.mounts["attachments"]),
            (self.storage.tmp, self.habitat.mounts.get("tmp")),
        ):
            if volume is not None and root is not None:
                mounts[volume.id] = volume.mount(root, self.storage.thread_id)
        return mounts

    @cached_property
    def mounts_by_root(self) -> dict[PurePosixPath, VolumeMount | None]:
        roots: dict[PurePosixPath, VolumeMount | None] = {}
        for mount in self.mounts.values():
            roots[mount.root] = None if mount.root in roots else mount
        return roots

    @property
    def cwd(self) -> Path | PurePosixPath:
        """The working directory visible inside this workspace's habitat."""
        return self.habitat.path(self.storage.volume) / self.storage.directory

    @property
    def additional_dirs(self) -> list[Path | PurePosixPath]:
        """Additional project volumes, resolved inside this workspace's habitat."""
        return [
            self.habitat.path(volume) / self.storage.directory
            for volume in self.storage.additional_volumes
        ]

    @property
    def attachments_dir(self) -> PurePosixPath | None:
        """Writable attachment copies belonging to this thread inside the habitat."""
        if self.storage.attachments is None:
            return None
        mount = self.mounts.get(self.storage.attachments.id)
        return mount.root if mount is not None else None

    @property
    def tmp_dir(self) -> PurePosixPath | None:
        """Thread-scoped temporary directory inside the habitat."""
        if self.storage.tmp is None:
            return None
        mount = self.mounts.get(self.storage.tmp.id)
        return mount.root if mount is not None else None

    @property
    def writable_dirs(self) -> list[Path | PurePosixPath]:
        """Extra projects, shared dependencies, and this thread's files."""
        return [
            *self.additional_dirs,
            *self.habitat.writable_dirs,
            *(
                path
                for path in (self.attachments_dir, self.tmp_dir)
                if path is not None
            ),
        ]

    @property
    def tool_environment(self) -> dict[str, str]:
        """Thread-local settings for tools, separate from the shared runtime."""
        env = self.habitat.environment
        if self.tmp_dir is not None:
            env["TMPDIR"] = str(self.tmp_dir)
        return env

    def reference(self, path: str) -> HabitatFileData:
        """Find the innermost mount. Duplicate roots are ambiguous."""
        if self.storage.thread_id is None or self.storage.owner_id is None:
            raise PermissionError("A file requires its owning thread's workspace")
        target = self.mounts[self.storage.volume.id].root / path
        root = target
        while root not in self.mounts_by_root:
            if root == root.parent:
                raise PermissionError("File is outside the selected workspace")
            root = root.parent
        mount = self.mounts_by_root[root]
        if mount is None:
            raise PermissionError("File matches multiple volumes at the same root")
        return HabitatFileData(
            thread_id=self.storage.thread_id,
            volume_id=mount.volume.id,
            relative_path=mount.relative(target),
        )

    @asynccontextmanager
    async def open_file(
        self, source: HabitatFileData
    ) -> AsyncGenerator[OutboundAttachment]:
        """Stream one authorized file from this workspace without copying to core."""
        if self.storage.owner_id is None or source.thread_id != self.storage.thread_id:
            raise PermissionError("A file requires its owning thread's workspace")
        mount = self.mounts.get(source.volume_id)
        if mount is None:
            raise PermissionError("Volume is not selected by this workspace")
        path = mount.resolve(source.relative_path)
        filesystem = self.habitat.filesystem
        resolved = PurePosixPath(await filesystem.realpath(str(path)))
        if not resolved.is_relative_to(mount.root):
            raise PermissionError("File resolves outside the authorized directory")
        async with (
            filesystem.open(str(resolved), "rb") as (reader, size),
            aclosing(prefetch(reader, expected_size=size)) as chunks,
        ):
            name = source.relative_path.name
            yield OutboundAttachment(
                name=name,
                media_type=mimetypes.guess_type(name)[0] or "application/octet-stream",
                size=size,
                chunks=chunks,
            )

    async def write_attachment(
        self, stored: FileVariant, chunks: AsyncIterator[bytes]
    ) -> MaterializedFile:
        """Copy streamed bytes into a fresh directory under this thread's attachments volume.

        Successful copies survive invocation completion; failed transfers are
        cleaned up under a shielded cancel scope.
        """
        attachments = self.storage.attachments
        thread_directory = self.attachments_dir
        if (
            attachments is None
            or thread_directory is None
            or self.storage.owner_id is None
            or self.storage.thread_id is None
        ):
            raise ValueError(
                "File materialization requires an owned attachments volume"
            )
        validate_writable_filename(stored.name)
        filesystem = self.habitat.filesystem
        allocated: PurePosixPath | None = None
        try:
            if not (await filesystem.stat(str(thread_directory.parent))).is_dir:
                raise NotADirectoryError(str(thread_directory.parent))
            if await filesystem.realpath(str(thread_directory)) != str(
                thread_directory
            ):
                raise PermissionError(
                    "Attachment directory resolves outside its allocation"
                )
            await self.habitat.mkdir(thread_directory, exist_ok=True)
            directory = thread_directory / str(uuid7())
            path = directory / stored.name
            materialized = MaterializedFile(
                file=stored,
                thread_id=self.storage.thread_id,
                volume_id=attachments.id,
                relative_path=path.relative_to(thread_directory.parent),
            )
            await self.habitat.mkdir(directory)
            allocated = directory
            if await filesystem.realpath(str(directory)) != str(directory):
                raise PermissionError(
                    "Attachment directory resolves outside its allocation"
                )
            async with filesystem.open(str(path), "xb") as (writer, _):
                async for chunk in chunks:
                    if await writer.write(chunk) != len(chunk):
                        raise OSError("Incomplete attachment write")
            return materialized
        except BaseException:
            if allocated is not None:
                with CancelScope(shield=True):
                    await filesystem.remove(str(allocated))
            raise

    async def filesystem(self) -> WorkspaceFileSystem:
        """Expose only selected working volumes through the filesystem channel."""
        roots = {
            volume.id: str(self.mounts[volume.id].root)
            for volume in [self.storage.volume, *self.storage.additional_volumes]
        }
        backend = RemoteFileSystem(await self.habitat.rpc())
        return WorkspaceFileSystem(
            self.habitat,
            backend,
            roots,
            max_message_bytes=self.habitat.config.rpc_max_message_bytes,
            worktree=self.storage.worktree,
        )
