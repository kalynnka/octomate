"""Command backend for upstream workspace operations over the terminal RPC."""

import asyncio
import math
import signal
from collections.abc import Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import ClassVar

import anyio
from pydantic_ai.workspaces import (
    CommandResult,
    WorkspaceCommand,
    WorkspaceOutputLimitError,
    WorkspaceTimeoutError,
    WorkspaceUnavailableError,
)

from octomate.habitat.reh.client import RehClient, RehError
from octomate.habitat.reh.filesystem import FileType, RemoteFileSystem
from octomate.habitat.reh.process import RehProcessError


@dataclass
class RemoteCommands:
    capture_limit: ClassVar[int] = 10 * 1024 * 1024  # Combined stdout/stderr ceiling.
    env_allowlist: ClassVar[tuple[str, ...]] = (
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TMPDIR",
        "TMP",
        "TEMP",
        "PYTHONDONTWRITEBYTECODE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    )

    client: RehClient
    node: str
    cwd: str
    ref: None = field(default=None, init=False)

    async def working_dir(self) -> str:
        try:
            info = await RemoteFileSystem(self.client).stat(self.cwd)
        except (OSError, RehError) as error:
            raise WorkspaceUnavailableError(
                f"Remote workspace directory {self.cwd} is unavailable"
            ) from error
        if not info.type & FileType.DIRECTORY:
            raise WorkspaceUnavailableError(
                f"Remote workspace directory {self.cwd} is not a directory"
            )
        return self.cwd

    async def run(
        self,
        command: WorkspaceCommand,
        *,
        shell: bool = False,
        env: Mapping[str, str] | None = None,
        # Required by upstream SupportsCommands; this backend enforces the deadline.
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> CommandResult:
        if isinstance(command, str) != shell:
            raise TypeError("Use shell=True for a string command, shell=False for argv")
        if not command:
            raise ValueError("Command must not be empty")
        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("Timeout must be finite and positive")
        argv = (
            ("/bin/sh", "-c", command) if isinstance(command, str) else tuple(command)
        )
        await self.working_dir()
        stdout, stderr = bytearray(), bytearray()

        def capture(buffer: bytearray, data: bytes) -> None:
            if overflow.cancel_called:
                return
            buffer.extend(data)
            if len(stdout) + len(stderr) > self.capture_limit:
                overflow.cancel()

        try:
            async with (
                asyncio.timeout(timeout),
                AsyncExitStack() as resources,
            ):
                overflow = resources.enter_context(anyio.CancelScope())
                process = await resources.enter_async_context(
                    self.client.connect(
                        self.node,
                        argv,
                        workdir=self.cwd,
                        env=dict(env or {}),
                        stderr=None,
                        stderr_bytes=lambda data: capture(stderr, data),
                        check=False,
                        env_allowlist=self.env_allowlist,
                    )
                )
                await process.send_eof()
                async for chunk in process:
                    capture(stdout, chunk)
                result = await asyncio.shield(process.exited)
        except RehProcessError as error:
            await self.working_dir()
            if error.code not in ("ENOENT", "EACCES"):
                raise WorkspaceUnavailableError(
                    "Remote command could not start"
                ) from error
            return CommandResult(
                exit_code=127 if error.code == "ENOENT" else 126,
                stdout="",
                stderr=str(error),
            )
        except RehError as error:
            raise WorkspaceUnavailableError(
                "Remote command connection failed"
            ) from error
        except TimeoutError:
            raise WorkspaceTimeoutError(
                "Remote command timed out",
                stdout=stdout.decode(errors="replace"),
                stderr=stderr.decode(errors="replace"),
            ) from None
        if overflow.cancel_called:
            raise WorkspaceOutputLimitError(
                "Remote command output exceeded 10 MiB; redirect output to a file and read part of it",
                limit=self.capture_limit,
                stdout=stdout[: 64 * 1024].decode(errors="replace"),
                stderr=stderr[: 64 * 1024].decode(errors="replace"),
            )
        await self.working_dir()
        code = result.code
        if code is None:
            if result.signal is None:
                raise RehError("Remote process exited without an exit code or signal")
            code = -signal.Signals[result.signal].value
        return CommandResult(
            exit_code=code,
            stdout=stdout.decode(errors="replace"),
            stderr=stderr.decode(errors="replace"),
        )
