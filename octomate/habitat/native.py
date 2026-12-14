"""Host execution under the selected harness's own controls."""

import asyncio
import os
import socket
import stat
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import ClassVar

import anyio
from anyio.abc import SocketStream
from anyio.to_thread import run_sync
from octomate_protocol.config import HabitatType
from pydantic_ai.workspaces import (
    CommandResult,
    WorkspaceCommand,
)
from uuid_utils.compat import uuid7

from octomate.config.habitat import NativeHabitatConfig
from octomate.habitat.base import Habitat, HabitatError, RehPaths
from octomate.habitat.local import LocalWorkspaceBackend
from octomate.schemas.volumes import Volume


@dataclass(kw_only=True)
class NativeHabitat(Habitat):
    """Native agent execution with an on-demand host REH filesystem service."""

    type: ClassVar[HabitatType] = HabitatType.native
    config: NativeHabitatConfig = field(default_factory=NativeHabitatConfig)  # ty: ignore[incompatible-mutable-override]

    host_path: Path = field(default_factory=Path.cwd)
    runtime: TemporaryDirectory[str] | None = field(
        default=None, init=False, repr=False
    )

    @property
    def reh_directory(self) -> PurePosixPath:
        if self.config.reh_dir is None:
            raise HabitatError(
                "Install VSCodium REH and set reh_dir for native workspace RPC"
            )
        return PurePosixPath(self.config.reh_dir.resolve())

    async def prepare_reh(self) -> RehPaths:
        self.runtime = await run_sync(
            lambda: TemporaryDirectory(prefix="octomate-native-reh-", dir="/tmp")
        )
        root = Path(self.runtime.name)
        return RehPaths(runtime=PurePosixPath(root), socket=root / "rpc.sock")

    @cached_property
    def id(self) -> str:
        return f"{self.type}-{uuid7().hex}"

    def workspace_backend(self, cwd: str) -> LocalWorkspaceBackend:
        return LocalWorkspaceBackend(cwd)

    async def mkdir(self, path: PurePosixPath, *, exist_ok: bool = False) -> None:
        target = anyio.Path(path)
        try:
            await target.mkdir()
        except FileExistsError:
            if not exist_ok or not stat.S_ISDIR((await target.lstat()).st_mode):
                raise

    def path(self, volume: Volume) -> Path:
        return Path(super().path(volume))

    async def start_runtime(self) -> None:
        return

    async def stop(self) -> None:
        await self.stop_reh()
        if self.runtime is not None:
            await run_sync(self.runtime.cleanup)
            self.runtime = None

    @asynccontextmanager
    async def resident(
        self, *command: str, workdir: str, env: dict[str, str] | None = None
    ) -> AsyncGenerator[SocketStream]:
        """Keep a native helper attached to its mounted storage over duplex stdio."""
        parent, child = socket.socketpair()
        with parent, child:
            async with await SocketStream.from_socket(parent) as stream:
                process = await asyncio.create_subprocess_exec(
                    *command,
                    cwd=workdir,
                    env={
                        key: os.environ[key]
                        for key in ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE")
                        if key in os.environ
                    }
                    | (env or {}),
                    stdin=child.fileno(),
                    stdout=child.fileno(),
                )
                child.close()
                try:
                    yield stream
                finally:
                    with anyio.move_on_after(5, shield=True):
                        await process.wait()
                    if process.returncode is None:
                        process.kill()
                        with anyio.CancelScope(shield=True):
                            await process.wait()

    bootstrap = resident

    async def run(
        self,
        command: WorkspaceCommand,
        *,
        workdir: str,
        shell: bool = False,
        env: Mapping[str, str] | None = None,
        # Match the upstream command contract; LocalWorkspaceBackend enforces it.
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> CommandResult:
        if not command:
            raise ValueError("Command must not be empty")
        return await LocalWorkspaceBackend(workdir).run(
            command, shell=shell, env=env, timeout=timeout
        )
