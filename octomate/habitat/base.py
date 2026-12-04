"""Shared habitat lifecycle and managed runtime capabilities."""

import asyncio
import builtins
import math
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import ClassVar, TypedDict

from anyio.abc import ByteStream
from octomate_protocol.config import HabitatType
from pydantic import UUID7, BaseModel
from pydantic_ai.workspaces import (
    CommandResult,
    Workspace,
    WorkspaceCommand,
    WorkspaceOutputLimitError,
    WorkspaceTimeoutError,
    WorkspaceUnavailableError,
)
from yarl import URL

from octomate.config.habitat import BaseHabitatConfig
from octomate.habitat.client import ExecutorClient
from octomate.habitat.executor import (
    CommandEvent,
    CommandRequest,
    CommandResponse,
    FileError,
    OperationError,
    Request,
    ValueErrorResponse,
    execute,
    file_errors,
)
from octomate.habitat.reh import RehServer
from octomate.habitat.reh.client import RehCallError, RehClient, RehError
from octomate.habitat.reh.commands import RemoteCommands
from octomate.habitat.reh.filesystem import RemoteFileSystem
from octomate.habitat.reh.process import RehProcess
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
        request: Request,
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


@dataclass(kw_only=True)
class ManagedHabitat(Habitat):
    """One registered user's storage and managed execution lifetime."""

    user_id: UUID7  # The registered user whose private runtime this is.
    host_path: Path  # Owner storage and the executor's startup directory.
    executor: ExecutorClient | None = field(default=None, init=False, repr=False)
    executor_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock, init=False, repr=False
    )
    reh: RehServer | None = field(default=None, init=False, repr=False)
    reh_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)

    async def rpc(self) -> RehClient:
        """Open a new authenticated REH connection; the habitat owns the service."""
        raise HabitatError("This habitat does not provide a remote host service")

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
            async with await self.rpc() as client:
                if self.reh is None:
                    raise HabitatError("Remote host service is not initialized")
                async with RehProcess.open(
                    client,
                    str(self.reh.directory / "node"),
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
        async with await self.rpc() as client:
            try:
                # REH normalizes '..' before following symlinks.
                if ".." not in target.parts:
                    return await RemoteFileSystem(client).realpath(path)
            except RehCallError as error:
                if error.name != "EntryNotFound (FileSystemError)":
                    exception = (
                        PermissionError
                        if error.name == "NoPermissions (FileSystemError)"
                        else OSError
                    )
                    raise exception(str(error)) from error
            if self.reh is None:
                raise HabitatError("Remote host service is not initialized")
            return await Workspace(
                RemoteCommands(
                    client, str(self.reh.directory / "node"), str(self.reh.workdir)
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
