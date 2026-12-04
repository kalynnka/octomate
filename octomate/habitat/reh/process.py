"""Pipe-based children carried by the upstream terminal RPC."""

from __future__ import annotations

import asyncio
import base64
import logging
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal, Self

import anyio
from anyio.abc import ByteStream
from pydantic import Base64Bytes, BaseModel, Field, JsonValue, TypeAdapter
from pydantic_core import to_json

from octomate.habitat.reh.client import RehClient, RehError, RpcValue

logger = logging.getLogger(__name__)


class TerminalOutput(BaseModel):
    data: str


class TerminalData(BaseModel):
    id: int
    event: str | TerminalOutput


class TerminalExit(BaseModel):
    id: int
    event: int | None


class TerminalCreated(BaseModel):
    persistentTerminalId: int


class ProcessReady(BaseModel):
    type: Literal["ready", "started", "stdoutClosed"]


class ProcessOutput(BaseModel):
    type: Literal["stdout", "stderr"]
    data: Base64Bytes


class ProcessAccepted(BaseModel):
    type: Literal["accepted"]
    error: str | None


class ProcessExit(BaseModel):
    type: Literal["exit"]
    code: int | None
    signal: str | None


class ProcessError(BaseModel):
    type: Literal["error"]
    message: str
    code: str | None = None


class RehProcessError(RehError):
    code: str | None  # Node's process error code, including ENOENT on spawn failure.

    def __init__(self, error: ProcessError) -> None:
        self.code = error.code
        super().__init__(f"Remote process failed: {error.message}")


process_message = TypeAdapter(
    Annotated[
        ProcessReady | ProcessOutput | ProcessAccepted | ProcessExit | ProcessError,
        Field(discriminator="type"),
    ]
)


@dataclass
class RehProcess(ByteStream):
    """A child with independent pipes; the PTY carries only framed adapter messages."""

    client: RehClient
    id: int
    stderr: Callable[[str], None] | None
    stderr_bytes: Callable[[bytes], None] | None = None
    check: bool = True  # Raise on nonzero exit for resident callers.
    ready: asyncio.Future[None] = field(init=False)
    started: asyncio.Future[None] = field(init=False)
    exited: asyncio.Future[ProcessExit] = field(init=False)
    accepted: asyncio.Future[None] | None = field(default=None, init=False)
    output: asyncio.Queue[bytes | Exception | None] = field(
        default_factory=lambda: asyncio.Queue(16), init=False
    )
    writing: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)
    buffered: bytes = field(default=b"", init=False)
    pending_stderr: bytes = field(default=b"", init=False)
    errors: deque[bytes] = field(default_factory=lambda: deque(maxlen=16), init=False)
    terminal_buffer: str = field(default="", init=False)
    input_ended: bool = field(default=False, init=False)
    output_ended: bool = field(default=False, init=False)
    closed: bool = field(default=False, init=False)
    failure: Exception | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        loop = asyncio.get_running_loop()
        self.ready = loop.create_future()
        self.started = loop.create_future()
        self.exited = loop.create_future()

    @classmethod
    @asynccontextmanager
    async def open(
        cls,
        client: RehClient,
        node: str,
        command: tuple[str, ...],
        *,
        workdir: str,
        env: dict[str, str] | None,
        stderr: Callable[[str], None] | None,
        stderr_bytes: Callable[[bytes], None] | None = None,
        check: bool = True,
    ) -> AsyncGenerator[Self]:
        if not command:
            raise ValueError("Command must not be empty")
        source = await anyio.Path(Path(__file__).with_suffix(".mjs")).read_text()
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
            client.listen("remoteterminal", "$onProcessDataEvent") as data,
            client.listen("remoteterminal", "$onProcessExitEvent") as exits,
        ):
            process = cls(
                client, await cls.create(client, arguments), stderr, stderr_bytes, check
            )
            reader = asyncio.create_task(process.read_terminal(data, exits))
            failed = False
            try:
                start = await client.call("remoteterminal", "$start", [process.id])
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
                        }
                    )
                    await asyncio.shield(process.started)
                yield process
            except BaseException:
                failed = True
                raise
            finally:
                await process.finish(reader, failed=failed)

    @staticmethod
    async def create(client: RehClient, arguments: dict[str, JsonValue]) -> int:
        creating = asyncio.create_task(
            client.call("remoteterminal", "$createProcess", arguments)
        )
        try:
            result = await asyncio.shield(creating)
        except asyncio.CancelledError:
            with anyio.CancelScope(shield=True):
                created = TerminalCreated.model_validate(await creating)
                await client.call(
                    "remoteterminal", "$shutdown", [created.persistentTerminalId, True]
                )
            raise
        return TerminalCreated.model_validate(result).persistentTerminalId

    async def finish(self, reader: asyncio.Task[None], *, failed: bool) -> None:
        with anyio.CancelScope(shield=True):
            async with AsyncExitStack() as cleanup:
                cleanup.push_async_callback(self.stop_reader, reader)
                cleanup.push_async_callback(self.terminate)
                if failed:
                    self.close_output()
                    return
                await self.aclose()

    async def stop_reader(self, reader: asyncio.Task[None]) -> None:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
        for future in (self.ready, self.started, self.exited, self.accepted):
            if future is not None and future.done() and not future.cancelled():
                future.exception()

    async def terminate(self) -> None:
        try:
            if self.ready.done() and self.failure is None and not self.exited.done():
                await self.write_frame({"type": "terminate"})
                async with asyncio.timeout(3):
                    await asyncio.shield(self.exited)
        finally:
            await self.client.call("remoteterminal", "$shutdown", [self.id, True])

    async def read_terminal(
        self, data: AsyncIterator[RpcValue], exits: AsyncIterator[RpcValue]
    ) -> None:
        incoming = asyncio.ensure_future(anext(data))
        exiting = asyncio.ensure_future(anext(exits))
        try:
            while True:
                done, _ = await asyncio.wait(
                    (incoming, exiting), return_when=asyncio.FIRST_COMPLETED
                )
                if incoming in done:
                    event = TerminalData.model_validate(incoming.result())
                    incoming = asyncio.ensure_future(anext(data))
                    await self.receive_terminal(event)
                    continue
                event = TerminalExit.model_validate(exiting.result())
                if event.id != self.id:
                    exiting = asyncio.ensure_future(anext(exits))
                    continue
                if not self.exited.done():
                    raise RehError(
                        "Process adapter exited without reporting the child outcome"
                    )
                return
        except Exception as error:
            self.failure = error
            for future in (self.ready, self.started, self.exited, self.accepted):
                if future is not None and not future.done():
                    future.set_exception(error)
            await self.output.put(error)
        finally:
            incoming.cancel()
            exiting.cancel()
            await asyncio.gather(incoming, exiting, return_exceptions=True)

    async def receive_terminal(self, event: TerminalData) -> None:
        if event.id != self.id:
            return
        chunk = event.event if isinstance(event.event, str) else event.event.data
        lines = (self.terminal_buffer + chunk).split("\n")
        self.terminal_buffer = lines.pop()
        for line in lines:
            await self.dispatch(line)
        await self.client.call(
            "remoteterminal",
            "$acknowledgeDataEvent",
            [self.id, len(chunk.encode("utf-16-le")) // 2],
        )

    async def dispatch(self, line: str) -> None:
        message = process_message.validate_json(line)
        match message:
            case ProcessReady(type="ready"):
                self.ready.set_result(None)
            case ProcessReady(type="started"):
                self.started.set_result(None)
            case ProcessReady(type="stdoutClosed"):
                if not self.closed:
                    await self.output.put(None)
            case ProcessOutput(type="stdout"):
                if not self.closed:
                    await self.output.put(message.data)
            case ProcessOutput(type="stderr"):
                self.deliver_stderr(message.data)
            case ProcessAccepted():
                if self.accepted is not None and not self.accepted.done():
                    if message.error is None or self.input_ended:
                        self.accepted.set_result(None)
                    else:
                        self.accepted.set_exception(
                            anyio.BrokenResourceError(message.error)
                        )
            case ProcessExit():
                self.deliver_stderr(b"", final=True)
                self.exited.set_result(message)
                if self.accepted is not None and not self.accepted.done():
                    if self.input_ended:
                        self.accepted.set_result(None)
                    else:
                        self.accepted.set_exception(anyio.BrokenResourceError())
            case ProcessError():
                raise RehProcessError(message)

    def deliver_stderr(self, data: bytes, *, final: bool = False) -> None:
        if data:
            self.errors.append(data)
            if self.stderr_bytes is not None:
                self.stderr_bytes(data)
        if self.stderr is None:
            return
        lines = (self.pending_stderr + data).split(b"\n")
        self.pending_stderr = lines.pop()
        for line in lines:
            self.stderr(line.decode("utf-8", "replace").rstrip("\r"))
        if self.pending_stderr and (final or len(self.pending_stderr) >= 4096):
            self.stderr(self.pending_stderr.decode("utf-8", "replace"))
            self.pending_stderr = b""

    async def write_frame(self, value: JsonValue) -> None:
        if self.failure is not None:
            raise self.failure
        await self.client.call(
            "remoteterminal", "$input", [self.id, to_json(value).decode() + "\n"]
        )

    async def send(self, item: bytes) -> None:
        async with self.writing:
            if self.input_ended or self.closed:
                raise anyio.ClosedResourceError
            if self.exited.done():
                raise anyio.BrokenResourceError
            for offset in range(0, len(item), 4096):
                self.accepted = asyncio.get_running_loop().create_future()
                await self.write_frame(
                    {
                        "type": "input",
                        "data": base64.b64encode(item[offset : offset + 4096]).decode(),
                    }
                )
                await asyncio.shield(self.accepted)

    async def send_eof(self) -> None:
        async with self.writing:
            if self.input_ended:
                return
            self.input_ended = True
            if self.exited.done():
                return
            self.accepted = asyncio.get_running_loop().create_future()
            await self.write_frame({"type": "endInput"})
            await asyncio.shield(self.accepted)

    async def receive(self, max_bytes: int = 65536) -> bytes:
        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        if self.closed:
            raise anyio.ClosedResourceError
        if not self.buffered:
            if self.output_ended:
                raise anyio.EndOfStream
            value = await self.output.get()
            if isinstance(value, Exception):
                raise value
            if value is None:
                self.output_ended = True
                raise anyio.EndOfStream
            self.buffered = value
        result, self.buffered = self.buffered[:max_bytes], self.buffered[max_bytes:]
        return result

    async def aclose(self) -> None:
        if self.closed:
            return
        self.close_output()
        try:
            async with asyncio.timeout(5):
                await self.send_eof()
                result = await asyncio.shield(self.exited)
        except TimeoutError:
            await self.write_frame({"type": "terminate"})
            async with asyncio.timeout(3):
                await asyncio.shield(self.exited)
            raise RehError("Remote process did not exit after closing stdin") from None
        if self.check and result.code != 0:
            logger.error(
                "Remote process failed (exit %s, signal %s): %s",
                result.code,
                result.signal,
                b"".join(self.errors).decode("utf-8", "replace"),
            )
            raise RehError(
                f"Remote process failed (exit {result.code}, signal {result.signal}); check process stderr"
            )

    def close_output(self) -> None:
        self.closed = True
        while not self.output.empty():
            self.output.get_nowait()
        self.output.put_nowait(None)
