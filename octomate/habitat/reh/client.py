"""Core-side management RPC for the VSCodium remote host."""

from __future__ import annotations

import asyncio
import struct
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Self, TypedDict

from pydantic import BaseModel, JsonValue, SecretStr, TypeAdapter
from pydantic_core import to_json
from uuid_utils.compat import uuid7
from websockets.asyncio.client import ClientConnection, connect, unix_connect

json_adapter: TypeAdapter[JsonValue] = TypeAdapter(JsonValue)
header_adapter = TypeAdapter(list[int | str])


class RehError(RuntimeError):
    """A failed remote-host connection or RPC operation."""


class RehEnvironment(BaseModel):
    """Process identity returned by the remote host's environment channel."""

    pid: int
    os: int
    arch: str


class ConnectionOptions(TypedDict):
    compression: None
    ping_interval: None
    proxy: None
    max_size: int
    open_timeout: float
    close_timeout: float


def encode(value: JsonValue) -> bytes:
    """Encode the JSON subset of Code-OSS IPC values."""
    if value is None:
        return b"\x00"
    if isinstance(value, list):
        kind, size = 4, len(value)
        payload = b"".join(encode(item) for item in value)
    elif isinstance(value, str):
        kind, payload = 1, value.encode()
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


def decode(data: bytes, offset: int = 0) -> tuple[JsonValue, int]:
    """Decode one bounded IPC value; binary channels are not exposed yet."""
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
        items: list[JsonValue] = []
        for _ in range(size):
            value, offset = decode(data, offset)
            items.append(value)
        return items, offset
    end = offset + size
    if end > len(data):
        raise RehError("Truncated RPC payload")
    if kind == 1:
        return data[offset:end].decode(), end
    if kind == 5:
        return json_adapter.validate_json(data[offset:end]), end
    raise RehError(f"Unsupported RPC value type: {kind}")


@dataclass
class RehClient:
    """One authenticated connection, with serialized management calls."""

    socket: ClientConnection = field(repr=False)
    max_message_bytes: int  # Inbound WebSocket message and IPC payload limit.
    sequence: int = 0
    acknowledged: int = 0
    request_id: int = 0
    buffer: bytes = field(default=b"", repr=False)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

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

    async def message(self) -> tuple[list[int | str], JsonValue]:
        kind, payload = await self.receive()
        while kind != 1:
            kind, payload = await self.receive()
        header, offset = decode(payload)
        body, end = decode(payload, offset)
        if end != len(payload):
            raise RehError("Unexpected trailing RPC data")
        return header_adapter.validate_python(header), body

    async def call(
        self, channel: str, command: str, args: JsonValue = None
    ) -> JsonValue:
        """Call a JSON-valued channel method; subscriptions are not exposed yet."""
        try:
            async with self.lock, asyncio.timeout(10):
                self.request_id += 1
                await self.send(
                    1,
                    encode([100, self.request_id, channel, command]) + encode(args),
                )
                header, body = await self.message()
                if header == [201, self.request_id]:
                    return body
                if header in ([202, self.request_id], [203, self.request_id]):
                    raise RehError(f"Remote host rejected {channel}.{command}")
                raise RehError("Unexpected RPC response")
        except (TimeoutError, asyncio.CancelledError):
            await self.close()
            raise

    async def environment(self) -> RehEnvironment:
        response = await self.call(
            "remoteextensionsenvironment",
            "getEnvironmentData",
            {"remoteAuthority": "octomate"},
        )
        return RehEnvironment.model_validate(response)

    async def close(self) -> None:
        await self.socket.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()
