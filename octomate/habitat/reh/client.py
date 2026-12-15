"""Core-side management RPC for the VSCodium remote host."""

from __future__ import annotations

import asyncio
import struct
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Self, TypedDict

import anyio
from pydantic import BaseModel, JsonValue, SecretStr, TypeAdapter
from pydantic_core import to_json
from uuid_utils.compat import uuid7
from websockets.asyncio.client import ClientConnection, connect, unix_connect
from websockets.protocol import State

if TYPE_CHECKING:
    from octomate.habitat.reh.process import RehProcess

json_adapter: TypeAdapter[JsonValue] = TypeAdapter(JsonValue)
header_adapter = TypeAdapter(list[int | str])


class RpcModel(BaseModel):
    """A model whose JSON representation can be sent directly as an IPC object."""


type RpcValue = JsonValue | bytes | list[RpcValue]
type RpcPayload = RpcValue | RpcModel


class RehError(RuntimeError):
    """A failed remote-host connection or RPC operation."""


class RehFailure(RpcModel):
    """Error fields carried by Code-OSS PromiseError responses."""

    name: str
    message: str


class RehCallError(RehError):
    name: str  # Upstream error name, including filesystem error codes.

    def __init__(self, failure: RehFailure) -> None:
        self.name = failure.name
        super().__init__(f"Remote host rejected RPC: {failure.name}: {failure.message}")


class RehEnvironment(BaseModel):
    """Process identity returned by the remote host's environment channel."""

    pid: int
    os: int
    arch: str


class TerminalCreated(BaseModel):
    persistentTerminalId: int


class ConnectionOptions(TypedDict):
    compression: None
    ping_interval: None
    proxy: None
    max_size: int
    open_timeout: float
    close_timeout: float


def encode(value: RpcPayload) -> bytes:
    """Encode Code-OSS IPC values; Python bytes use the VSBuffer wire type."""
    if value is None:
        return b"\x00"
    if isinstance(value, list):
        kind, size = 4, len(value)
        payload = b"".join(encode(item) for item in value)
    elif isinstance(value, str):
        kind, payload = 1, value.encode()
        size = len(payload)
    elif isinstance(value, bytes):
        kind, payload = 3, value
        size = len(payload)
    else:
        kind, payload = 5, to_json(value)
        size = len(payload)
    length = bytearray()
    while size > 127:
        length.append((size & 127) | 128)
        size >>= 7
    length.append(size)
    return bytes([kind]) + length + payload


def decode(data: bytes, offset: int = 0) -> tuple[RpcValue, int]:
    """Decode one bounded IPC value, including Buffer and VSBuffer payloads."""
    if offset >= len(data):
        raise RehError("Truncated RPC value")
    kind = data[offset]
    offset += 1
    if kind == 0:
        return None, offset
    size = 0
    for shift in range(0, 35, 7):
        if offset >= len(data):
            raise RehError("Truncated RPC length")
        byte = data[offset]
        offset += 1
        size |= (byte & 127) << shift
        if not byte & 128:
            break
    else:
        raise RehError("Invalid RPC length")
    if kind == 6:
        return size - (1 << 32) if size & (1 << 31) else size, offset
    if kind == 4:
        items: list[RpcValue] = []
        for _ in range(size):
            value, offset = decode(data, offset)
            items.append(value)
        return items, offset
    end = offset + size
    if end > len(data):
        raise RehError("Truncated RPC payload")
    if kind == 1:
        return data[offset:end].decode(), end
    if kind in (2, 3):
        return data[offset:end], end
    if kind == 5:
        return json_adapter.validate_json(data[offset:end]), end
    raise RehError(f"Unsupported RPC value type: {kind}")


@dataclass
class RehClient:
    """One authenticated connection carrying channel calls and event subscriptions."""

    socket: ClientConnection = field(repr=False)
    max_message_bytes: int  # Inbound WebSocket message and IPC payload limit.
    sequence: int = 0
    acknowledged: int = 0
    request_id: int = 0
    buffer: bytes = field(default=b"", repr=False)
    pending: dict[int, asyncio.Future[RpcValue]] = field(
        default_factory=dict, repr=False
    )
    listeners: dict[int, asyncio.Queue[RpcValue | Exception]] = field(
        default_factory=dict, repr=False
    )
    reader: asyncio.Task[None] | None = field(default=None, repr=False)
    failure: Exception | None = field(default=None, repr=False)

    @property
    def connected(self) -> bool:
        return (
            self.failure is None
            and self.reader is not None
            and not self.reader.done()
            and self.socket.state is State.OPEN
        )

    @classmethod
    async def open(
        cls, endpoint: str | Path, token: SecretStr, *, max_message_bytes: int
    ) -> Self:
        query = f"/?reconnectionToken={uuid7()}&reconnection=false"
        options: ConnectionOptions = {
            "compression": None,
            "ping_interval": None,
            "proxy": None,
            "max_size": max_message_bytes,
            "open_timeout": 10,
            "close_timeout": 0.2,
        }
        socket = (
            await unix_connect(str(endpoint), uri=f"ws://localhost{query}", **options)
            if isinstance(endpoint, Path)
            else await connect(endpoint + query, **options)
        )
        client = cls(socket, max_message_bytes)
        try:
            async with asyncio.timeout(10):
                await client.send(
                    2,
                    to_json(
                        {
                            "type": "auth",
                            "auth": token.get_secret_value(),
                            "data": "octomate",
                        }
                    ),
                )
                await client.control("sign")
                await client.send(
                    2,
                    to_json(
                        {
                            "type": "connectionType",
                            "signedData": token.get_secret_value(),
                            "desiredConnectionType": 1,
                            "args": {},
                        }
                    ),
                )
                await client.control("ok")
                await client.send(
                    1, encode({"remoteAuthority": "octomate", "clientId": "renderer"})
                )
                await client.send(1, encode([200]) + encode(None))
                header, _ = await client.message()
                if header != [200]:
                    raise RehError("Remote host did not initialize its RPC channels")
            client.reader = asyncio.create_task(client.read_messages())
            return client
        except BaseException:
            await client.close()
            raise

    async def send(self, kind: int, payload: bytes) -> None:
        if kind == 1:
            self.sequence += 1
        await self.socket.send(
            struct.pack(
                ">BIII",
                kind,
                self.sequence if kind == 1 else 0,
                self.acknowledged,
                len(payload),
            )
            + payload
        )

    async def receive(self) -> tuple[int, bytes]:
        while True:
            if len(self.buffer) >= 13:
                kind, sequence, _, size = struct.unpack(">BIII", self.buffer[:13])
                if size > self.max_message_bytes:
                    raise RehError("RPC frame exceeds the message limit")
                if len(self.buffer) >= 13 + size:
                    break
            chunk = await self.socket.recv()
            if not isinstance(chunk, bytes):
                raise RehError("Expected a binary RPC frame")
            self.buffer += chunk
        payload, self.buffer = self.buffer[13 : 13 + size], self.buffer[13 + size :]
        if kind == 1:
            self.acknowledged = sequence
            await self.send(3, b"")
        return kind, payload

    async def control(self, expected: str) -> None:
        kind, payload = await self.receive()
        value = json_adapter.validate_json(payload)
        if kind != 2 or not isinstance(value, dict) or value.get("type") != expected:
            raise RehError("Remote host rejected authentication or connection setup")

    async def message(self) -> tuple[list[int | str], RpcValue]:
        kind, payload = await self.receive()
        while kind != 1:
            kind, payload = await self.receive()
        header, offset = decode(payload)
        body, end = decode(payload, offset)
        if end != len(payload):
            raise RehError("Unexpected trailing RPC data")
        return header_adapter.validate_python(header), body

    def dispatch(self, header: list[int | str], body: RpcValue) -> None:
        match header:
            case [204, int(request_id)]:
                if queue := self.listeners.get(request_id):
                    try:
                        queue.put_nowait(body)
                    except asyncio.QueueFull:
                        self.listeners.pop(request_id)
                        while not queue.empty():
                            queue.get_nowait()
                        queue.put_nowait(RehError("RPC event consumer is too slow"))
            case [201 | 202 | 203 as kind, int(request_id)]:
                future = self.pending.get(request_id)
                if future is None or future.done():
                    return
                if kind == 201:
                    future.set_result(body)
                elif kind == 202:
                    future.set_exception(RehCallError(RehFailure.model_validate(body)))
                else:
                    future.set_exception(
                        RehError(f"Remote host rejected RPC: {body!r}")
                    )
            case _:
                raise RehError("Unexpected RPC response")

    async def read_messages(self) -> None:
        try:
            while True:
                self.dispatch(*await self.message())
        except Exception as error:
            self.failure = error
        finally:
            failure = self.failure or RehError("RPC connection closed")
            self.failure = failure
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(failure)
            for queue in self.listeners.values():
                if queue.full():
                    queue.get_nowait()
                queue.put_nowait(failure)
            await self.socket.close()

    async def call(self, channel: str, command: str, args: RpcValue = None) -> RpcValue:
        """Call an upstream channel method, preserving binary results and errors."""
        if self.failure is not None:
            raise self.failure
        if self.reader is None:
            raise RehError("RPC connection is not initialized")
        self.request_id += 1
        request_id = self.request_id
        future: asyncio.Future[RpcValue] = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        try:
            async with asyncio.timeout(10):
                await self.send(
                    1,
                    encode([100, request_id, channel, command]) + encode(args),
                )
                return await future
        except (TimeoutError, asyncio.CancelledError):
            await self.send(1, encode([101, request_id]) + encode(None))
            raise
        finally:
            self.pending.pop(request_id, None)

    @asynccontextmanager
    async def listen(
        self, channel: str, event: str, args: RpcValue = None, *, capacity: int = 0
    ) -> AsyncGenerator[AsyncIterator[RpcValue]]:
        """Subscribe until context exit; events share the connection with calls."""
        if self.failure is not None:
            raise self.failure
        if self.reader is None:
            raise RehError("RPC connection is not initialized")
        self.request_id += 1
        request_id = self.request_id
        queue: asyncio.Queue[RpcValue | Exception] = asyncio.Queue(capacity)
        self.listeners[request_id] = queue

        async def events() -> AsyncIterator[RpcValue]:
            while True:
                value = await queue.get()
                if isinstance(value, Exception):
                    raise value
                yield value

        try:
            await self.send(1, encode([102, request_id, channel, event]) + encode(args))
            yield events()
        finally:
            self.listeners.pop(request_id, None)
            if self.failure is None:
                with anyio.CancelScope(shield=True):
                    await self.send(1, encode([103, request_id]) + encode(None))

    async def environment(self) -> RehEnvironment:
        response = await self.call(
            "remoteextensionsenvironment",
            "getEnvironmentData",
            {"remoteAuthority": "octomate"},
        )
        return RehEnvironment.model_validate(response)

    @asynccontextmanager
    async def connect(
        self,
        node: str,
        command: tuple[str, ...],
        *,
        workdir: str,
        env: dict[str, str] | None,
        stderr: Callable[[str], None] | None,
        stderr_bytes: Callable[[bytes], None] | None = None,
        check: bool = True,
        env_allowlist: tuple[str, ...] | None = None,
    ) -> AsyncGenerator[RehProcess]:
        """Launch a child over terminal RPC and own its process context."""
        # Local import avoids a cycle with the process stream's RPC error/value types.
        from octomate.habitat.reh.process import RehProcess

        if not command:
            raise ValueError("Command must not be empty")
        source = await anyio.Path(Path(__file__).with_name("process.mjs")).read_text()
        arguments: dict[str, JsonValue] = {
            "configuration": {"terminal.integrated.detectLocale": "off"},
            "resolvedVariables": {},
            "envVariableCollections": [],
            "shellLaunchConfig": {
                "executable": node,
                "args": ["--input-type=module", "-e", source],
                "cwd": workdir,
                "useShellEnvironment": False,
                "isFeatureTerminal": True,
            },
            "workspaceId": "octomate",
            "workspaceName": "octomate",
            "workspaceFolders": [],
            "activeWorkspaceFolder": None,
            "shouldPersistTerminal": False,
            "options": {
                "shellIntegration": {
                    "enabled": False,
                    "suggestEnabled": False,
                    "nonce": "",
                },
                "windowsUseConptyDll": False,
                "isScreenReaderOptimized": False,
            },
            "cols": 80,
            "rows": 24,
            "unicodeVersion": "11",
            "resolverEnv": {},
        }
        async with (
            self.listen("remoteterminal", "$onProcessDataEvent") as data,
            self.listen("remoteterminal", "$onProcessExitEvent") as exits,
        ):
            process = RehProcess(
                self, await self.create_process(arguments), stderr, stderr_bytes, check
            )
            reader = asyncio.create_task(process.read_terminal(data, exits))
            failed = False
            try:
                start = await self.call("remoteterminal", "$start", [process.id])
                if isinstance(start, dict) and "message" in start:
                    raise RehError(
                        "Remote terminal could not start the process adapter"
                    )
                async with asyncio.timeout(10):
                    await asyncio.shield(process.ready)
                    # The comprehension widens the value type to JsonValue for the wire payload.
                    await process.write_frame(
                        {
                            "type": "start",
                            "command": list(command),
                            "cwd": workdir,
                            "env": {key: value for key, value in (env or {}).items()},  # noqa: C416
                            "envAllowlist": list(env_allowlist)
                            if env_allowlist is not None
                            else None,
                        }
                    )
                    await asyncio.shield(process.started)
                yield process
            except BaseException:
                failed = True
                raise
            finally:
                await process.finish(reader, failed=failed)

    async def create_process(self, arguments: dict[str, JsonValue]) -> int:
        creating = asyncio.create_task(
            self.call("remoteterminal", "$createProcess", arguments)
        )
        try:
            result = await asyncio.shield(creating)
        except asyncio.CancelledError:

            async def release() -> None:
                # Keep ownership of the allocation through repeated Task.cancel().
                with anyio.CancelScope(shield=True):
                    created = TerminalCreated.model_validate(await creating)
                    await self.call(
                        "remoteterminal",
                        "$shutdown",
                        [created.persistentTerminalId, True],
                    )

            try:
                async with anyio.create_task_group() as tasks:
                    tasks.start_soon(release)
            except ExceptionGroup as group:
                raise group.exceptions[0] from None
            raise
        return TerminalCreated.model_validate(result).persistentTerminalId

    async def close(self) -> None:
        await self.socket.close()
        if self.reader is not None:
            await self.reader
