"""Pydantic AI workspace access to a core-authorized managed habitat invocation."""

from collections.abc import Mapping
from dataclasses import dataclass

from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.workspaces import (
    CommandResult,
    FileEntry,
    LocalWorkspaceBackend,
    SupportsCommands,
    SupportsFilesystem,
    SupportsRealpath,
    WorkspaceBackend,
    WorkspaceCommand,
    WorkspaceRef,
)

from octomate.habitat import WorkspaceHabitat
from octomate.habitat.base import Habitat, ManagedHabitat
from octomate.habitat.reh.workspace import WorkspaceFileSystem
from octomate.managers.habitat import Invocation


@dataclass
class HabitatWorkspace[DepsT](AbstractCapability[DepsT]):
    """Resolve workspace history only within the current authorized invocation."""

    invocation: Invocation

    def get_workspace(
        self, ctx: RunContext[DepsT], *, ref: WorkspaceRef | None
    ) -> WorkspaceBackend:
        return HabitatWorkspaceBackend(self.invocation, ref=ref)


class HabitatWorkspaceBackend(
    WorkspaceBackend, SupportsCommands, SupportsFilesystem, SupportsRealpath
):
    """Borrow a prepared habitat; core retains ownership of its lifetime.

    A history reference is checked against the authorized invocation, never used
    to select another habitat or working directory.
    """

    habitat: Habitat
    cwd: str
    filesystem: LocalWorkspaceBackend | WorkspaceFileSystem
    env: dict[str, str]
    reference: WorkspaceRef

    def __init__(self, invocation: Invocation, *, ref: WorkspaceRef | None = None):
        self.habitat = invocation.habitat
        self.cwd = str(invocation.cwd)
        self.filesystem = (
            WorkspaceFileSystem(self.habitat, self.cwd)
            if isinstance(self.habitat, ManagedHabitat)
            else LocalWorkspaceBackend(self.cwd)
        )
        self.env = (
            self.habitat.environment()
            if isinstance(self.habitat, WorkspaceHabitat)
            else {}
        ) | invocation.environment
        self.reference = WorkspaceRef(
            provider="octomate",
            id=f"{invocation.owner_id}/{invocation.volume.id}",
        )
        if ref is not None and ref != self.ref:
            raise ValueError(
                "Workspace reference does not match the authorized invocation"
            )

    @property
    def ref(self) -> WorkspaceRef:
        return self.reference

    async def working_dir(self) -> str:
        return await self.filesystem.working_dir()

    async def read_bytes(self, path: str) -> bytes:
        return await self.filesystem.read_bytes(path)

    async def write_bytes(self, path: str, data: bytes) -> None:
        await self.filesystem.write_bytes(path, data)

    async def stat(self, path: str) -> FileEntry:
        return await self.filesystem.stat(path)

    async def list_dir(self, path: str) -> list[FileEntry]:
        return list(await self.filesystem.list_dir(path))

    async def make_dir(self, path: str) -> None:
        await self.filesystem.make_dir(path)

    async def remove(self, path: str) -> None:
        await self.filesystem.remove(path)

    async def exists(self, path: str) -> bool:
        return await self.filesystem.exists(path)

    async def realpath(self, path: str) -> str:
        return await self.filesystem.realpath(path)

    async def run(
        self,
        command: WorkspaceCommand,
        *,
        shell: bool = False,
        env: Mapping[str, str] | None = None,
        # Required by upstream SupportsCommands; enforced by the habitat.
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> CommandResult:
        return await self.habitat.run(
            command,
            workdir=self.cwd,
            shell=shell,
            env=self.env | dict(env or {}),
            timeout=timeout,
        )
