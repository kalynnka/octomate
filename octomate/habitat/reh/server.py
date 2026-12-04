"""A habitat-owned REH service, independent of its core RPC connections."""

from __future__ import annotations

import asyncio
import secrets
from contextlib import AsyncExitStack
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

import anyio
from anyio.abc import ByteStream
from anyio.streams.buffered import BufferedByteReceiveStream
from pydantic import SecretStr
from pydantic_core import to_json

from octomate.habitat.reh.client import RehClient, RehError

if TYPE_CHECKING:
    from octomate.habitat.base import ManagedHabitat


class RehServer:
    habitat: ManagedHabitat
    directory: PurePosixPath
    state: PurePosixPath
    workdir: PurePosixPath
    socket_path: Path | None
    token: SecretStr
    ready: asyncio.Future[str | Path]
    task: asyncio.Task[None]
    stream: ByteStream | None
    closed: bool
    failure: Exception | None

    def __init__(
        self,
        habitat: ManagedHabitat,
        directory: PurePosixPath,
        state: PurePosixPath,
        workdir: PurePosixPath,
        *,
        socket_path: Path | None = None,
    ) -> None:
        self.habitat = habitat
        self.directory = directory
        self.state = state
        self.workdir = workdir
        self.socket_path = socket_path
        self.token = SecretStr(secrets.token_urlsafe(32))
        self.ready = asyncio.get_running_loop().create_future()
        self.stream = None
        self.closed = False
        self.failure = None
        self.task = asyncio.create_task(self.run())

    async def run(self) -> None:
        # Runtime import avoids the base habitat's dependency on its REH owner.
        from octomate.habitat.base import HostedHabitat

        try:
            source = await anyio.Path(
                Path(__file__).with_name("server.mjs")
            ).read_text()
            if self.closed:
                return
            async with AsyncExitStack() as stack:
                stream = await stack.enter_async_context(
                    self.habitat.bootstrap(
                        str(self.directory / "node"),
                        "--input-type=module",
                        "-e",
                        source,
                        str(self.directory),
                        workdir=str(self.workdir),
                        env={"HOME": str(self.habitat.mounts["home"] or self.workdir)},
                    )
                )
                self.stream = stream
                await stream.send(
                    to_json(
                        {
                            "state": str(self.state),
                            "token": self.token.get_secret_value(),
                            "socketPath": str(self.socket_path)
                            if self.socket_path
                            else None,
                        }
                    )
                    + b"\n"
                )
                if self.closed:
                    await stream.send_eof()
                reader = BufferedByteReceiveStream(stream)
                listener = await self.read_listener(reader)
                endpoint: str | Path
                if self.socket_path is not None:
                    endpoint = self.socket_path
                elif isinstance(self.habitat, HostedHabitat):
                    address = await stack.enter_async_context(
                        self.habitat.publish(int(listener))
                    )
                    endpoint = address.replace("http://", "ws://", 1)
                else:
                    raise RehError(
                        "REH requires a Unix socket or a published guest port"
                    )
                self.ready.set_result(endpoint)
                async for _ in reader:
                    pass
                if not self.closed:
                    raise RehError("Remote host exited while its habitat was active")
        except Exception as error:
            self.failure = error
            if not self.ready.done():
                self.ready.set_exception(error)
        finally:
            self.stream = None
            if not self.ready.done():
                self.ready.cancel()

    async def read_listener(self, reader: BufferedByteReceiveStream) -> bytes:
        """Bound startup while waiting for the upstream listener readiness banner."""
        banner = b"Extension host agent listening on "
        try:
            async with asyncio.timeout(20):
                line = await reader.receive_until(b"\n", 65536)
                while not line.startswith(banner):
                    line = await reader.receive_until(b"\n", 65536)
        except anyio.IncompleteRead as error:
            raise RehError(
                "Remote host exited before listener readiness; check process stderr"
            ) from error
        return line.removeprefix(banner)

    async def connect(self) -> RehClient:
        if self.closed:
            raise RehError("Remote host is closed")
        endpoint = await asyncio.shield(self.ready)
        if self.task.done():
            raise RehError("Remote host has exited") from self.failure
        return await RehClient.open(
            endpoint,
            self.token,
            max_message_bytes=self.habitat.config.rpc_max_message_bytes,
        )

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        with anyio.CancelScope(shield=True):
            try:
                if self.stream is not None:
                    await self.stream.send_eof()
                async with asyncio.timeout(10):
                    await asyncio.shield(self.task)
            finally:
                if not self.task.done():
                    self.task.cancel()
                    await asyncio.gather(self.task, return_exceptions=True)
                if self.ready.done() and not self.ready.cancelled():
                    self.ready.exception()
