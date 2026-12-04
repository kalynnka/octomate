"""Command backend for upstream workspace operations over the terminal RPC."""

import asyncio
import math
import signal
from collections.abc import Mapping
from dataclasses import dataclass, field

from pydantic_ai.workspaces import (
    CommandResult,
    WorkspaceCommand,
    WorkspaceTimeoutError,
)

from octomate.habitat.reh.client import RehClient, RehError
from octomate.habitat.reh.process import RehProcess, RehProcessError


@dataclass
class RemoteCommands:
    client: RehClient
    node: str
    cwd: str
    ref: None = field(default=None, init=False)

    async def working_dir(self) -> str:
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
        stdout, stderr = bytearray(), bytearray()
        try:
            async with (
                asyncio.timeout(timeout),
                RehProcess.open(
                    self.client,
                    self.node,
                    argv,
                    workdir=self.cwd,
                    env=dict(env or {}),
                    stderr=None,
                    stderr_bytes=stderr.extend,
                    check=False,
                ) as process,
            ):
                await process.send_eof()
                async for chunk in process:
                    stdout.extend(chunk)
                result = await asyncio.shield(process.exited)
        except RehProcessError as error:
            if error.code != "ENOENT":
                raise
            return CommandResult(exit_code=127, stdout="", stderr=str(error))
        except TimeoutError:
            raise WorkspaceTimeoutError(
                "Remote command timed out",
                stdout=stdout.decode(errors="replace"),
                stderr=stderr.decode(errors="replace"),
            ) from None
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
