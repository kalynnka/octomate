"""Shared habitat lifecycle and managed runtime capabilities."""

from __future__ import annotations

import asyncio
import secrets
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import (
    AbstractAsyncContextManager,
    AsyncExitStack,
    asynccontextmanager,
    nullcontext,
)
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path, PurePosixPath
from typing import (
    TYPE_CHECKING,
    ClassVar,
    Literal,
    NotRequired,
    Protocol,
    Self,
    TypedDict,
    runtime_checkable,
)

import anyio
from anyio.abc import ByteStream
from anyio.streams.buffered import BufferedByteReceiveStream
from octomate_protocol.config import HabitatType
from pydantic import UUID7, HttpUrl, SecretStr
from pydantic_ai.workspaces import (
    CommandResult,
    Workspace,
    WorkspaceCommand,
    WorkspaceUnavailableError,
)
from pydantic_core import to_json
from yarl import URL

from octomate.config.habitat import HabitatConfig, HabitatMode
from octomate.habitat.local import LocalWorkspaceBackend
from octomate.habitat.reh.client import RehClient, RehError
from octomate.habitat.reh.commands import RemoteCommands
from octomate.habitat.reh.filesystem import FileType, RemoteFileSystem
from octomate.habitat.reh.workspace import RehWorkspaceBackend
from octomate.schemas.volumes import Volume
from octomate.types.volumes import PROFILE_DIRECTORY

if TYPE_CHECKING:
    from octomate.mcp.reh import RehMcpGateway


class HabitatError(RuntimeError):
    """An actionable failure safe to publish without guest or credential output."""


@dataclass(frozen=True, kw_only=True)
class ProxidCredential:
    """A process may use the placeholder only at the specified HTTPS endpoints."""

    endpoints: tuple[HttpUrl, ...]
    key: SecretStr = field(repr=False)
    placeholder: str = field(
        default_factory=secrets.token_urlsafe, init=False, repr=False
    )


@runtime_checkable
class HostedHabitat(Protocol):
    """Duplex process transport for an agent running inside the habitat."""

    def resident(
        self,
        *command: str,
        workdir: str,
        env: dict[str, str] | None = None,
        stderr: Callable[[str], None] | None = None,
        credential: ProxidCredential | None = None,
    ) -> AbstractAsyncContextManager[ByteStream]: ...


@runtime_checkable
class PublishedHabitat(Protocol):
    """Expose a guest TCP service to core for the lifetime of the context."""

    def publish(self, port: int) -> AbstractAsyncContextManager[str]: ...


class Mounts(TypedDict):
    """Habitat-visible storage, with shared roles and arbitrary working-volume IDs."""

    home: PurePosixPath | None
    environments: PurePosixPath | None
    attachments: PurePosixPath | None
    tmp: NotRequired[PurePosixPath]
    working: dict[UUID7, PurePosixPath]


@dataclass(frozen=True)
class RehPaths:
    runtime: PurePosixPath  # Parent of disposable launch files inside the habitat.
    data: PurePosixPath | None = None  # None keeps data disposable.
    socket: Path | None = None  # Core Unix endpoint; None uses a published port.


@dataclass
class RehState:
    """Habitat-owned client and JS process state; lifecycle stays on the habitat."""

    client: RehClient | None = field(default=None, repr=False)
    gateways: dict[UUID7, RehMcpGateway] = field(
        default_factory=dict, init=False, repr=False
    )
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
class Habitat(ABC):
    """The execution environment core prepares for an agent invocation."""

    type: ClassVar[HabitatType]
    os_sandbox: ClassVar[bool] = (
        True  # Whether harnesses should install their own OS sandbox.
    )
    config: HabitatConfig  # This environment's settings, including core access.
    mode: HabitatMode  # Execution mode selected for this invocation.
    host_path: Path  # Host storage root, also exported by hosted providers.
    tmp_dir: PurePosixPath | None = None  # Only set on an invocation's habitat copy.
    reh: RehState = field(default_factory=RehState, init=False, repr=False)

    mounts: Mounts = field(
        default_factory=lambda: Mounts(
            home=None,
            environments=None,
            attachments=None,
            working={},
        ),
        repr=False,
    )  # Shared owner storage and each project's or chat's independent working volume.

    resources: AsyncExitStack = field(
        default_factory=AsyncExitStack, init=False, repr=False, compare=False
    )  # Clients released by core before stopping this environment.

    @property
    def environment(self) -> dict[str, str]:
        """Process settings derived from this habitat's prepared shared storage."""
        settings: dict[str, str] = {}
        home = self.mounts["home"]
        if home is not None:
            settings["HOME"] = str(home)
        root = self.mounts["environments"]
        if root is not None:
            settings.update(
                OCTOMATE_ENVIRONMENTS_DIR=str(root),
                UV_CACHE_DIR=str(root / "uv"),
                npm_config_cache=str(root / "npm"),
                npm_config_store_dir=str(root / "pnpm"),
            )
        return settings

    @property
    def tool_environment(self) -> dict[str, str]:
        """Thread-local settings for tools, separate from the shared runtime."""
        env = self.environment
        if self.tmp_dir is not None:
            env["TMPDIR"] = str(self.tmp_dir)
        return env

    @property
    def writable_dirs(self) -> list[PurePosixPath]:
        """Shared dependency storage authorized for every run in this habitat."""
        root = self.mounts["environments"]
        return [root] if root is not None else []

    @property
    def environment_instruction(self) -> str:
        """Tell every harness where package managers can retain dependencies."""
        root = self.mounts["environments"]
        if root is None:
            return ""
        return (
            f"Persistent dependency storage: {root}\n"
            "This owner-private directory survives threads and habitat restarts. "
            "Use package managers to create, update and reuse environments here "
            "for each skill or project. Package-manager caches are configured in "
            "the process environment. Keep reusable installations outside temporary "
            "workspaces and use their interpreters or executables explicitly."
        )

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

    def scope(
        self,
        cwd: Path,
        *,
        additional_dirs: tuple[Path, ...] = (),
        read_only: bool = False,
        read_paths: tuple[Path, ...] = (),
        state_paths: tuple[Path, ...] = (),
        required_credentials: frozenset[PurePosixPath] = frozenset(),
    ) -> AbstractAsyncContextManager[Self]:
        """Reuse already accessible workspace directories without changing permissions."""
        if read_only or read_paths or state_paths or required_credentials:
            raise HabitatError(
                "This habitat cannot apply per-invocation access restrictions"
            )
        return nullcontext(self)

    @cached_property
    def filesystem(self) -> LocalWorkspaceBackend | RehWorkspaceBackend:
        """Shared backend for absolute paths in this habitat."""
        return self.workspace_backend(str(self.reh_workdir))

    @abstractmethod
    def workspace_backend(
        self, cwd: str
    ) -> LocalWorkspaceBackend | RehWorkspaceBackend:
        """Bind workspace operations and removal guards to one working directory."""

    @abstractmethod
    async def mkdir(self, path: PurePosixPath, *, exist_ok: bool = False) -> None:
        """Create one directory. Only an existing non-symlink directory may be reused."""

    def mount_key(
        self, volume: Volume
    ) -> Literal["home", "environments", "attachments", "tmp"] | None:
        if volume.is_profile:
            if volume.usage != self.type:
                raise HabitatError("Profile belongs to another habitat provider")
            return "home"
        if volume.usage in ("environments", "attachments", "tmp"):
            return volume.usage
        return None

    def path(self, volume: Volume) -> Path | PurePosixPath:
        """The volume location visible to the harness in this environment."""
        key = self.mount_key(volume)
        if key is not None and key in self.mounts:
            return self.mounts[key] or volume.path
        return self.mounts["working"].get(volume.id, volume.path)

    async def prepare(self, *volumes: Volume) -> None:
        """Make the runtime and requested volume roots ready for an invocation."""
        for volume in volumes:
            path = PurePosixPath(self.path(volume))
            key = self.mount_key(volume)
            if key is not None:
                self.mounts[key] = path
        await self.start()
        if not volumes:
            return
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
            key = self.mount_key(volume)
            if key is not None:
                self.mounts[key] = path
            else:
                self.mounts["working"][volume.id] = path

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
        """Working directory used to launch the REH server."""
        return PurePosixPath(self.host_path)

    @abstractmethod
    async def prepare_reh(self, stack: AsyncExitStack) -> RehPaths:
        """Prepare REH runtime storage, optional persistent data and a Unix socket."""
        ...

    async def run_reh(self, ready: asyncio.Future[str | Path]) -> None:
        """Keep the JS server and its published endpoint within the habitat lifetime."""
        try:
            directory = self.reh_directory
            source = await anyio.Path(
                Path(__file__).with_name("reh") / "server.mjs"
            ).read_text()
            async with AsyncExitStack() as stack:
                paths = await self.prepare_reh(stack)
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
                elif isinstance(self, PublishedHabitat):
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
    def idle_timeout(self) -> float:
        """Seconds to retain the runtime after its last invocation or connection."""
        return self.config.idle_timeout

    @abstractmethod
    def bootstrap(
        self,
        *command: str,
        workdir: str,
        env: dict[str, str] | None = None,
    ) -> AbstractAsyncContextManager[ByteStream]:
        """Attach directly to a provider process over duplex stdio, including REH startup."""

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


@dataclass(kw_only=True)
class ManagedHabitat(Habitat, ABC):
    """One registered user's storage and managed execution lifetime."""

    host_executables: ClassVar[bool] = (
        False  # Can launch SDK binaries installed on the host.
    )
    shared_directories: ClassVar[tuple[str, ...]] = (
        "tree",
        "projects",
        "attachments",
        "tmp",
        "environments",
    )
    name: str = "default"  # Configured habitat name, independent of the owner.
    user_id: UUID7  # The registered user whose private runtime this is.
    protected_paths: frozenset[PurePosixPath] | None = (
        None  # None disables per-path profile rules.
    )

    @property
    def host_home(self) -> Path:
        return self.host_path.resolve() / PROFILE_DIRECTORY / self.type

    @property
    def workspace_home(self) -> Path:
        """The host agent's private profile, outside the VM's writable mounts."""
        return self.host_home.with_name(f"{self.type}-workspace")

    def prepare_profile(self, volume: Volume) -> None:
        home = self.host_home
        if (
            volume.owner_id != self.user_id
            or self.mount_key(volume) != "home"
            or volume.path != home
            or home.resolve() != home
        ):
            raise HabitatError("Profile must use its own directory without symlinks")
        home.mkdir(parents=True, exist_ok=True)
        if not self.host_executables and "workspace" in self.config.modes:
            profile = self.workspace_home
            if profile.resolve() != profile:
                raise HabitatError("Workspace profile must not be a symlink")
            profile.mkdir(mode=0o700, exist_ok=True)

    async def prepare(self, *volumes: Volume) -> None:
        shared: list[Volume] = []
        for volume in volumes:
            if not volume.is_profile:
                shared.append(volume)
                continue
            await asyncio.to_thread(self.prepare_profile, volume)
            self.mounts["home"] = PurePosixPath(self.path(volume))
        await super().prepare(*shared)

    async def remove(self) -> None:
        """Release persistent runtime resources, if any, after stopping."""

    def command_prefix(self) -> list[str]:
        """Launch confined commands from a host-side workspace plugin."""
        raise HabitatError("This habitat does not support a workspace command launcher")

    def workspace_command(
        self,
        command: tuple[str, ...],
        *,
        cwd: str,
        additional_dirs: tuple[str, ...] = (),
    ) -> tuple[str, ...]:
        """Confine a remote workspace tool to the invocation's selected projects."""
        raise HabitatError("This habitat does not support remote workspace commands")

    def workspace_backend(self, cwd: str) -> RehWorkspaceBackend:
        return RehWorkspaceBackend(self, cwd)

    async def mkdir(self, path: PurePosixPath, *, exist_ok: bool = False) -> None:
        files = RemoteFileSystem(await self.rpc())
        try:
            await files.mkdir(str(path))
        except FileExistsError:
            if not exist_ok or (await files.stat(str(path))).type != FileType.DIRECTORY:
                raise

    @asynccontextmanager
    async def resident(
        self,
        *command: str,
        workdir: str,
        env: dict[str, str] | None = None,
        stderr: Callable[[str], None] | None = None,
        credential: ProxidCredential | None = None,
    ) -> AsyncGenerator[ByteStream]:
        """Launch through REH while retaining the caller's ordinary pipe transport."""
        if credential is not None:
            raise HabitatError("This habitat cannot proxy bearer credentials")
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
            raise HabitatError("Habitat process RPC failed") from error

    async def run(
        self,
        command: WorkspaceCommand,
        *,
        workdir: str,
        shell: bool = False,
        env: Mapping[str, str] | None = None,
        # Required by upstream SupportsCommands; enforced by the RPC backend.
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> CommandResult:
        try:
            client = await self.rpc()
        except (HabitatError, RehError) as error:
            raise WorkspaceUnavailableError("Habitat RPC is unavailable") from error
        return await RemoteCommands(
            client, str(self.reh_directory / "node"), workdir
        ).run(command, shell=shell, env=env, timeout=timeout)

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
