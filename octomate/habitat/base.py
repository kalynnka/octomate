"""Shared habitat lifecycle and managed runtime capabilities."""

import asyncio
import builtins
import math
import secrets
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import ClassVar, TypedDict

import anyio
from anyio.abc import ByteStream
from anyio.streams.buffered import BufferedByteReceiveStream
from octomate_protocol.config import HabitatType
from pydantic import UUID7, BaseModel, SecretStr
from pydantic_ai.workspaces import (
    CommandResult,
    Workspace,
    WorkspaceCommand,
    WorkspaceOutputLimitError,
    WorkspaceTimeoutError,
    WorkspaceUnavailableError,
)
from pydantic_core import to_json
from yarl import URL

from octomate.config.habitat import BaseHabitatConfig
from octomate.habitat.client import ExecutorClient
from octomate.habitat.executor import (
    CommandEvent,
    CommandRequest,
    CommandResponse,
    FileError,
    OperationError,
    ValueErrorResponse,
    execute,
    file_errors,
)
from octomate.habitat.reh.client import RehClient, RehError
from octomate.habitat.reh.commands import RemoteCommands
from octomate.habitat.reh.filesystem import RemoteFileSystem
from octomate.schemas.volumes import Volume


class HabitatError(RuntimeError):
    """An actionable failure safe to publish without guest or credential output."""


class Mounts(TypedDict):
    """Habitat-visible storage, with shared roles and arbitrary working-volume IDs."""

    home: PurePosixPath | None
    cache: PurePosixPath | None
    working: dict[UUID7, PurePosixPath]


@dataclass(kw_only=True)
class Habitat(ABC):
    """The execution environment core prepares for an agent invocation."""

    type: ClassVar[HabitatType]
    os_sandbox: ClassVar[bool] = (
        True  # Whether harnesses should install their own OS sandbox.
    )
    config: BaseHabitatConfig  # This environment's settings, including core access.

    mounts: Mounts = field(
        default_factory=lambda: Mounts(home=None, cache=None, working={}), repr=False
    )  # Shared owner storage and each project's or chat's independent working volume.

    resources: AsyncExitStack = field(
        default_factory=AsyncExitStack, init=False, repr=False, compare=False
    )  # Clients released by core before stopping this environment.

    @property
    def core_url(self) -> str:
        """Core's HTTP origin as reached from this runtime."""
        address = URL(str(self.config.core_address)).origin()
        match address.host:
            case "0.0.0.0":
                return str(address.with_host("127.0.0.1"))
            case "::":
                return str(address.with_host("::1"))
        return str(address)

    @property
    @abstractmethod
    def id(self) -> str:
        """Stable runtime identifier used for process routing and lifecycle operations."""

    def path(self, volume: Volume) -> Path | PurePosixPath:
        """The volume location visible to the harness in this environment."""
        usage = volume.usage
        if usage in ("home", "cache"):
            return self.mounts[usage] or volume.path
        return self.mounts["working"].get(volume.id, volume.path)

    async def prepare(self, *volumes: Volume) -> None:
        """Make the runtime and requested volume roots ready for an invocation."""
        for volume in volumes:
            path = PurePosixPath(self.path(volume))
            usage = volume.usage
            if usage in ("home", "cache"):
                self.mounts[usage] = path
        await self.start()
        script = Path(__file__).with_name("mount-volume.sh").read_text()
        preparations: list[asyncio.Task[CommandResult]] = []
        async with asyncio.TaskGroup() as tasks:
            for volume in volumes:
                source = self.path(volume)
                path = source.parent / ".mounts" / str(volume.id)
                preparations.append(
                    tasks.create_task(
                        self.run(
                            [
                                "/bin/sh",
                                "-c",
                                script,
                                "mount-volume",
                                str(source),
                                str(path.parent),
                                str(path),
                            ],
                            workdir=str(source),
                        )
                    )
                )
        for volume, preparation in zip(volumes, preparations, strict=True):
            result = preparation.result()
            if result.exit_code != 0:
                raise OSError(f"Could not mount volume directory: {result.stderr}")
            path = PurePosixPath(result.stdout.strip())
            usage = volume.usage
            if usage in ("home", "cache"):
                self.mounts[usage] = path
            else:
                self.mounts["working"][volume.id] = path

    @abstractmethod
    async def start(self) -> None:
        """Make provider execution available; native execution needs no runtime.

        prepare supplies home/cache paths before calling this hook, then mounts
        every requested volume before returning. Reused runtimes remain usable.
        """

    @abstractmethod
    async def stop(self) -> None:
        """Release the environment's runtime resources, preserving persistent data."""

    @abstractmethod
    async def run(
        self,
        command: WorkspaceCommand,
        *,
        workdir: str,
        shell: bool = False,
        env: Mapping[str, str] | None = None,
        # Match the upstream command contract; the execution backend enforces it.
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> CommandResult:
        """Run to completion with stdin closed and capture text stdout and stderr.

        Use argv by default, or a string with shell=True. Nonzero exits are results.
        Timeout and output-limit errors retain partial output; cancellation reaps
        the foreground process tree. Commands inherit only the backend's minimal
        environment plus explicit env values. workdir is a path inside this habitat.
        """

    async def request[T: BaseModel](
        self,
        request: CommandRequest,
        expected: builtins.type[T],
        *,
        workdir: str,
        on_event: Callable[[CommandEvent], None] | None = None,
    ) -> T:
        """Execute an operation; streamed commands deliver output only to on_event."""
        if isinstance(self, ManagedHabitat):
            async with self.executor_lock:
                if self.executor is None or self.executor.closed:
                    self.executor = ExecutorClient(self)
                    self.resources.push_async_callback(self.executor.close)
                client = self.executor
            response = await client.request(request, workdir, on_event)
        else:

            async def emit(event: CommandEvent) -> None:
                if on_event is not None:
                    on_event(event)

            response = await execute(request, workdir, emit if on_event else None)
        if isinstance(response, expected):
            return response
        match response:
            case OperationError(kind="timeout") as error:
                raise WorkspaceTimeoutError(
                    error.message, stdout=error.stdout, stderr=error.stderr
                )
            case OperationError(kind="output_limit") as error:
                raise WorkspaceOutputLimitError(
                    error.message,
                    limit=error.limit,
                    stdout=error.stdout,
                    stderr=error.stderr,
                )
            case OperationError() as error:
                raise WorkspaceUnavailableError(error.message)
            case FileError() as error:
                exception = file_errors[error.error_type]
                if error.errno is None:
                    raise exception(error.message)
                raise exception(error.errno, error.message, error.filename)
            case ValueErrorResponse() as error:
                raise ValueError(error.message)
            case _:
                raise RuntimeError("Guest returned an unexpected workspace response")


@dataclass(frozen=True)
class RehPaths:
    runtime: PurePosixPath  # Parent of disposable launch files inside the habitat.
    data: PurePosixPath | None = None  # None keeps data disposable.
    socket: Path | None = None  # Core Unix endpoint; None uses a published port.


@dataclass
class RehState:
    """Habitat-owned client and JS process state; lifecycle stays on the habitat."""

    client: RehClient | None = field(default=None, repr=False)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    ready: asyncio.Future[str | Path] | None = field(default=None, repr=False)
    task: asyncio.Task[None] | None = field(default=None, repr=False)
    stream: ByteStream | None = field(default=None, repr=False)
    failure: Exception | None = field(default=None, repr=False)
    token: SecretStr = field(
        default_factory=lambda: SecretStr(secrets.token_urlsafe(32)),
        repr=False,
    )
    closed: bool = False  # RPC admission stays closed until the habitat starts again.


@dataclass(kw_only=True)
class ManagedHabitat(Habitat):
    """One registered user's storage and managed execution lifetime."""

    user_id: UUID7  # The registered user whose private runtime this is.
    host_path: Path  # Owner storage and the executor's startup directory.
    executor: ExecutorClient | None = field(default=None, init=False, repr=False)
    executor_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock, init=False, repr=False
    )
    reh: RehState = field(default_factory=RehState, init=False, repr=False)

    async def start(self) -> None:
        async with self.reh.lock:
            await self.start_runtime()
            self.reh.closed = False

    @abstractmethod
    async def start_runtime(self) -> None:
        """Prepare provider execution before reopening RPC admission."""
        ...

    async def rpc(self) -> RehClient:
        """Borrow the habitat-owned RPC client; callers must not close it."""
        async with self.reh.lock:
            if self.reh.closed:
                raise HabitatError("Remote host is closed; start the habitat first")
            ready = self.reh.ready
            if ready is None:
                ready = asyncio.get_running_loop().create_future()
                self.reh.ready = ready
                self.reh.task = asyncio.create_task(self.run_reh(ready))
            endpoint = await asyncio.shield(ready)
            if self.reh.task is not None and self.reh.task.done():
                raise HabitatError("Remote host has exited") from self.reh.failure
            if self.reh.client is not None and self.reh.client.connected:
                return self.reh.client
            if self.reh.client is not None:
                await self.reh.client.close()
                self.reh.client = None
            self.reh.client = await RehClient.open(
                endpoint,
                self.reh.token,
                max_message_bytes=self.config.rpc_max_message_bytes,
            )
            return self.reh.client

    @property
    @abstractmethod
    def reh_directory(self) -> PurePosixPath:
        """Location of the REH distribution inside this habitat."""
        ...

    @property
    def reh_workdir(self) -> PurePosixPath:
        return PurePosixPath(self.host_path)

    @abstractmethod
    async def prepare_reh(self) -> RehPaths:
        """Prepare REH runtime storage, optional persistent data and a Unix socket."""
        ...

    async def run_reh(self, ready: asyncio.Future[str | Path]) -> None:
        """Keep the JS server and its published endpoint within the habitat lifetime."""
        try:
            directory = self.reh_directory
            paths = await self.prepare_reh()
            source = await anyio.Path(
                Path(__file__).with_name("reh") / "server.mjs"
            ).read_text()
            async with AsyncExitStack() as stack:
                stream = await stack.enter_async_context(
                    self.bootstrap(
                        str(directory / "node"),
                        "--input-type=module",
                        "-e",
                        source,
                        str(directory),
                        workdir=str(self.reh_workdir),
                        env={"HOME": str(self.mounts["home"] or self.reh_workdir)},
                    )
                )
                self.reh.stream = stream
                await stream.send(
                    to_json(
                        {
                            "runtime": str(paths.runtime),
                            "data": str(paths.data) if paths.data is not None else None,
                            "token": self.reh.token.get_secret_value(),
                            "socketPath": str(paths.socket) if paths.socket else None,
                        }
                    )
                    + b"\n"
                )
                reader = BufferedByteReceiveStream(stream)
                listener = await self.read_reh_listener(reader)
                if paths.socket is not None:
                    endpoint = paths.socket
                elif isinstance(self, HostedHabitat):
                    address = await stack.enter_async_context(
                        self.publish(int(listener))
                    )
                    endpoint = address.replace("http://", "ws://", 1)
                else:
                    raise RehError(
                        "REH requires a Unix socket or a published guest port"
                    )
                ready.set_result(endpoint)
                async for _ in reader:
                    pass
                if not self.reh.closed:
                    raise RehError("Remote host exited while its habitat was active")
        except Exception as error:
            self.reh.failure = error
            if not ready.done():
                ready.set_exception(error)
        finally:
            self.reh.stream = None
            if not ready.done():
                ready.cancel()

    async def read_reh_listener(self, reader: BufferedByteReceiveStream) -> bytes:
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

    async def stop_reh(self) -> None:
        """Finish acquisition, then close RPC admission and release the JS process."""
        with anyio.CancelScope(shield=True):
            async with self.reh.lock:
                self.reh.closed = True
                await self.close_reh()

    async def close_reh(self) -> None:
        task, ready = self.reh.task, self.reh.ready
        try:
            if self.reh.client is not None:
                await self.reh.client.close()
            if task is not None and ready is not None and not ready.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                return
            if self.reh.stream is not None:
                await self.reh.stream.send_eof()
            if task is None:
                return
            async with asyncio.timeout(10):
                await asyncio.shield(task)
        finally:
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if ready is not None and ready.done() and not ready.cancelled():
                ready.exception()
            self.reh.client = None
            self.reh.task = None
            self.reh.ready = None
            self.reh.failure = None

    @property
    @abstractmethod
    def idle_timeout(self) -> float:
        """Seconds to keep the runtime after its last invocation ends."""

    @asynccontextmanager
    async def resident(
        self,
        *command: str,
        workdir: str,
        env: dict[str, str] | None = None,
        stderr: Callable[[str], None] | None = None,
    ) -> AsyncGenerator[ByteStream]:
        """Launch through REH while retaining the caller's ordinary pipe transport."""
        if not command:
            raise ValueError("Command must not be empty")
        try:
            client = await self.rpc()
            async with client.connect(
                str(self.reh_directory / "node"),
                command,
                workdir=workdir,
                env=env,
                stderr=stderr,
            ) as process:
                yield process
        except RehError as error:
            raise HabitatError(str(error)) from error

    @abstractmethod
    def bootstrap(
        self,
        *command: str,
        workdir: str,
        env: dict[str, str] | None = None,
        stderr: Callable[[str], None] | None = None,
    ) -> AbstractAsyncContextManager[ByteStream]:
        """Start REH through the provider before its RPC service is available."""

    async def run(
        self,
        command: WorkspaceCommand,
        *,
        workdir: str,
        shell: bool = False,
        env: Mapping[str, str] | None = None,
        # Required by upstream SupportsCommands; enforced by the guest backend.
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> CommandResult:
        if isinstance(command, str) != shell:
            raise TypeError("Use shell=True for a string command, shell=False for argv")
        if not command:
            raise ValueError("Command must not be empty")
        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("Timeout must be finite and positive")
        response = await self.request(
            CommandRequest(
                command=command if isinstance(command, str) else list(command),
                shell=shell,
                env=dict(env or {}),
                timeout=timeout,
            ),
            CommandResponse,
            workdir=workdir,
        )
        return response.result

    async def realpath(self, path: str) -> str:
        """Resolve in the habitat, retaining missing components for workspace guards."""
        target = PurePosixPath(path)
        if not target.is_absolute():
            raise ValueError("Habitat filesystem paths must be absolute")
        client = await self.rpc()
        try:
            # REH normalizes '..' before following symlinks.
            if ".." not in target.parts:
                return await RemoteFileSystem(client).realpath(path)
        except FileNotFoundError:
            pass
        return await Workspace(
            RemoteCommands(
                client, str(self.reh_directory / "node"), str(self.reh_workdir)
            )
        ).realpath(path)


@dataclass(kw_only=True)
class WorkspaceHabitat(ManagedHabitat):
    """Owner storage with execution boundaries scoped to individual workspaces."""

    type: ClassVar[HabitatType] = HabitatType.workspace

    @abstractmethod
    def scope(
        self,
        cwd: Path,
        *,
        additional_dirs: tuple[Path, ...] = (),
        read_only: bool = False,
        read_paths: tuple[Path, ...] = (),
        state_paths: tuple[Path, ...] = (),
    ) -> AbstractAsyncContextManager["WorkspaceHabitat"]:
        """Prepare a workspace boundary and release its processes on context exit."""

    @abstractmethod
    def environment(self) -> dict[str, str]:
        """Minimal environment for processes within this execution boundary."""

    @abstractmethod
    def command_prefix(self) -> list[str]:
        """Launch a scoped command from a host-side harness.

        Append a JSON object with cwd, read_only and trusted read_paths, then
        the command argv. The launcher owns confinement, stdio and cleanup;
        OCTOMATE_EXECUTE_ENV carries explicit command environment as JSON.
        Startup failures include the marker 'habitat-execution-start:'.
        """


@dataclass(kw_only=True)
class HostedHabitat(ManagedHabitat):
    """An owner's environment capable of hosting complete agent harnesses."""

    type: ClassVar[HabitatType] = HabitatType.hosted

    @abstractmethod
    def publish(self, port: int) -> AbstractAsyncContextManager[str]:
        """Expose a hosted TCP service to core for the owning context."""
