"""Streaming file access for the native workspace backend."""

import os
import stat
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Literal

import anyio
from anyio.to_thread import run_sync
from pydantic_ai import workspaces


class LocalWorkspaceBackend(workspaces.LocalWorkspaceBackend):
    @asynccontextmanager
    async def open(
        self, path: str, mode: Literal["rb", "xb"]
    ) -> AsyncGenerator[tuple[anyio.AsyncFile[bytes], int]]:
        """Yield the open file and its initial size in bytes."""
        if not os.path.isabs(path):
            raise ValueError("Habitat filesystem paths must be absolute")

        def opener(name: str, flags: int) -> int:
            # A FIFO must not block the worker before the regular-file check.
            return os.open(name, flags | os.O_NONBLOCK | os.O_NOFOLLOW, 0o666)

        file = await anyio.open_file(path, mode, opener=opener)
        try:
            info = await run_sync(os.fstat, file.wrapped.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise OSError(f"not a regular file: {path!r}")
            yield file, info.st_size
        finally:
            with anyio.CancelScope(shield=True):
                await file.aclose()
