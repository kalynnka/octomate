"""Host execution under the selected harness's own controls."""

import asyncio
import os
import socket
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import ClassVar

import anyio
from anyio.abc import SocketStream
from octomate_protocol.config import HabitatType
from pydantic_ai.workspaces import (
    CommandResult,
    LocalWorkspaceBackend,
    WorkspaceCommand,
)
from uuid_utils.compat import uuid7

from octomate.config.habitat import NativeHabitatConfig
from octomate.habitat.base import Habitat
from octomate.schemas.volumes import Volume


@dataclass
class NativeHabitat(Habitat):
    """No separate runtime to acquire; adapters own harness policy and clients."""

    type: ClassVar[HabitatType] = HabitatType.native
    config: NativeHabitatConfig = field(default_factory=NativeHabitatConfig)  # ty: ignore[incompatible-mutable-override]

    @cached_property
    def id(self) -> str:
        return f"{self.type}-{uuid7().hex}"

    def path(self, volume: Volume) -> Path:
        return Path(super().path(volume))

    async def start(self) -> None:
        return

    async def stop(self) -> None:
        return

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
