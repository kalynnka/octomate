"""SRT-confined host processes with persistent owner storage."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import shlex
import shutil
import signal
import socket
import sys
from collections import deque
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import ClassVar

import anyio
from anyio import to_thread
from anyio.abc import ByteStream, SocketStream
from pydantic import UUID7
from pydantic_ai.workspaces import CommandResult, WorkspaceCommand

from octomate.config.habitat import SrtHabitatConfig
from octomate.habitat.base import HabitatError, Mounts, RehPaths, WorkspaceHabitat
from octomate.schemas.volumes import Volume

logger = logging.getLogger(__name__)


@dataclass(kw_only=True)
class SrtHabitat(WorkspaceHabitat):
    os_sandbox: ClassVar[bool] = False
    config: SrtHabitatConfig
    additional_dirs: tuple[Path, ...] = field(
        default=(), kw_only=True
    )  # Other selected project checkouts.
    # Read-only workspace; runtime and harness state stay writable.
    read_only: bool = False

    # Disposable runtime storage for workspace-scoped runs.
    scratch: Path | None = None
    read_paths: tuple[Path, ...] = ()  # Trusted runtimes for this scope.
    # Writable harness state outside the workspace.
    state_paths: tuple[Path, ...] = ()
    editor_runtime: Path | None = None  # Shared by SSH connections to one thread.

    settings: TemporaryDirectory[str] | None = field(default=None, init=False)
    executable: str | None = field(default=None, init=False)
    node: str | None = field(default=None, init=False)
    launcher: str = field(default="", init=False)
    processes: set[asyncio.subprocess.Process] = field(default_factory=set, init=False)

    @property
    def storage_roots(self) -> tuple[Path, ...]:
        home = self.mounts["home"]
        if self.scratch is not None or home is None:
            return (self.host_path, *self.additional_dirs)
        # Neither owner RPC nor a workspace grant should expose sibling homes.
        return (
            *(self.host_path / name for name in self.shared_directories),
            self.host_path / ".mounts",
            self.host_path / "cache",
            Path(home),
        )

    @asynccontextmanager
    async def editor_scope(
        self, thread_id: UUID7, primary: Volume, *additional: Volume
    ) -> AsyncGenerator[SrtHabitat]:
        """Keep the entire agent profile outside the editor's filesystem grants."""
        if self.settings is None:
            raise HabitatError("Prepare the habitat before attaching an editor")
        for volume in (primary, *additional):
            path = volume.path
            if (
                path.parent
                not in (self.host_path / "projects", self.host_path / "tree")
                or path != self.path(volume)
                or path != await anyio.Path(path).resolve()
            ):
                raise HabitatError("Editor access requires a direct working volume")
        home = self.host_path / ".editor" / thread_id.hex
        if home != await anyio.Path(home).resolve():
            raise HabitatError("Editor home must not use symlinks")
        editor = replace(
            self,
            config=self.config.model_copy(update={"read_paths": [], "reh_dir": None}),
            mounts=Mounts(
                home=PurePosixPath(home),
                environments=None,
                attachments=None,
                working={},
            ),
            editor_runtime=Path(await anyio.Path(self.settings.name).resolve())
            / thread_id.hex,
        )
        async with editor.scope(
            primary.path, additional_dirs=tuple(volume.path for volume in additional)
        ) as scoped:
            yield scoped

    @asynccontextmanager
    async def scope(
        self,
        cwd: Path,
        *,
        additional_dirs: tuple[Path, ...] = (),
        read_only: bool = False,
        read_paths: tuple[Path, ...] = (),
        state_paths: tuple[Path, ...] = (),
        required_credentials: frozenset[PurePosixPath] = frozenset(),
    ) -> AsyncGenerator[SrtHabitat]:
        # Other invocations can mount volumes while we resolve these paths.
        mounts = self.mounts.copy()
        mounts["working"] = mounts["working"].copy()
        root = Path(await anyio.Path(cwd).resolve())
        states = tuple(
            [
                Path(await anyio.Path(path).resolve())
                for path in (
                    *state_paths,
                    mounts["home"],
                    mounts["environments"],
                )
                if path is not None
            ]
        )
        additional = tuple(
            [Path(await anyio.Path(path).resolve()) for path in additional_dirs]
        )
        mounted = [
            Path(await anyio.Path(path).resolve())
            for path in mounts["working"].values()
        ]
        additional += tuple(
            path
            for path in mounted
            if path not in (root, *additional)
            and any(directory.is_relative_to(path) for directory in (root, *additional))
        )
        allowed = self.storage_roots
        if any(
            not any(path.is_relative_to(base) for base in allowed)
            for path in (root, *states, *additional)
        ):
            raise HabitatError(
                "Workspace and session storage must belong to the habitat owner"
            )
        with TemporaryDirectory(prefix="octo-", dir="/tmp") as scratch:
            # replace() gives each scope fresh init=False runtime state.
            habitat = replace(
                self,
                host_path=root,
                additional_dirs=additional,
                read_only=read_only,
                read_paths=self.read_paths + read_paths,
                scratch=Path(await anyio.Path(scratch).resolve()),
                state_paths=states,
                mounts=mounts,
            )
            if required_credentials:
                habitat.protected_paths -= required_credentials
            try:
                await habitat.prepare()
                yield habitat
            finally:
                with anyio.CancelScope(shield=True):
                    await habitat.stop()

    def command_prefix(self) -> list[str]:
        if self.settings is None or self.executable is None or self.node is None:
            raise HabitatError(
                "Prepare the workspace habitat before launching commands"
            )
        return [
            self.node,
            str(Path(__file__).with_name("srt-workspace.mjs")),
            json.dumps(
                {
                    "runtime": str(Path(self.executable).with_name("index.js")),
                    "settings": str(Path(self.settings.name) / "settings.json"),
                    "root": str(self.host_path),
                    "additional_dirs": [str(path) for path in self.additional_dirs],
                    "read_only": self.read_only,
                }
            ),
        ]

    @property
    def id(self) -> str:
        return f"srt-{self.name}-{self.user_id.hex}"

    def path(self, volume: Volume) -> PurePosixPath:
        path = volume.path.resolve()
        if volume.owner_id != self.user_id or not any(
            path.is_relative_to(root.resolve())
            for root in (self.host_path, *self.additional_dirs, *self.state_paths)
        ):
            raise HabitatError("Only the owner's volumes are visible in their habitat")
        return PurePosixPath(super().path(volume))

    @property
    def environment(self) -> dict[str, str]:
        state = self.scratch or self.host_path
        return {
            "PATH": os.pathsep.join(
                (
                    str(Path(sys.prefix) / "bin"),
                    str(Path(sys.base_prefix) / "bin"),
                    "/usr/bin",
                    "/bin",
                    "/usr/sbin",
                    "/sbin",
                )
            ),
            "HOME": str(self.mounts["home"] or state / "home"),
            "TMPDIR": str(state / "cache" / "tmp"),
            "PYTHONDONTWRITEBYTECODE": "1",
            # Local core/provider endpoints must use the proxy too; direct
            # loopback connections are denied by this habitat's policy.
            "NO_PROXY": "",
            "no_proxy": "",
        } | super().environment

    async def resolve_workdir(self, workdir: str) -> str:
        cwd = Path(await anyio.Path(workdir).resolve())
        if not any(
            cwd.is_relative_to(root)
            for root in (self.host_path, *self.additional_dirs, *self.state_paths)
        ):
            raise HabitatError(
                "SRT working directory must be inside the owner's storage"
            )
        return str(cwd)

    async def run(
        self,
        command: WorkspaceCommand,
        *,
        workdir: str,
        shell: bool = False,
        env: Mapping[str, str] | None = None,
        # Match the upstream command contract; RemoteCommands owns the deadline.
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> CommandResult:
        return await super().run(
            command,
            workdir=await self.resolve_workdir(workdir),
            shell=shell,
            env=self.environment | dict(env or {}),
            timeout=timeout,
        )

    async def start_runtime(self) -> None:
        if self.settings is None:
            if platform.system() != "Darwin":
                raise HabitatError(
                    "SRT habitat execution is currently qualified for macOS only"
                )
            executable = shutil.which(self.config.executable)
            if executable is None:
                raise HabitatError("Install SRT and configure its executable")
            await to_thread.run_sync(self.configure, executable)

    @property
    def reh_workdir(self) -> PurePosixPath:
        return self.mounts["home"] or super().reh_workdir

    @property
    def reh_directory(self) -> PurePosixPath:
        directory = self.config.reh_dir
        if directory is None:
            raise HabitatError("Install VSCodium REH and set reh_dir for SRT RPC")
        return PurePosixPath(directory.resolve())

    async def prepare_reh(self) -> RehPaths:
        await self.start_runtime()
        if self.settings is None:
            raise HabitatError("SRT policy is not prepared")
        state = Path(await anyio.Path(self.settings.name).resolve()) / "reh"
        return RehPaths(runtime=PurePosixPath(state), socket=state / "rpc.sock")

    def configure(self, executable: str) -> None:
        """Build a core-owned policy while keeping trusted runtimes outside its write scope."""
        self.host_path = self.host_path.resolve()
        node = shutil.which("node")
        if node is None:
            raise HabitatError("Install Node.js for the SRT SDK")
        runtimes = [Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve()]
        reh_directory = self.config.reh_dir
        if reh_directory is not None:
            reh_directory = reh_directory.resolve()
            if any(
                reh_directory.is_relative_to(root.resolve())
                for root in (self.host_path, *self.additional_dirs, *self.state_paths)
            ):
                raise HabitatError("Install REH outside owner-writable storage")
        if any(
            path.is_relative_to(self.host_path)
            for path in [Path(executable).resolve(), Path(node).resolve(), *runtimes]
        ):
            raise HabitatError(
                "Install trusted SRT, Node.js and Python runtimes outside owner-writable storage"
            )
        self.executable = str(Path(executable).resolve())
        self.node = str(Path(node).resolve())
        if not Path(self.executable).with_name("index.js").is_file():
            raise HabitatError(
                "Configure the srt executable from the @anthropic-ai/sandbox-runtime npm package"
            )
        self.launcher = Path(__file__).with_name("srt.mjs").read_text()
        for key in ("HOME", "TMPDIR"):
            Path(self.environment[key]).mkdir(parents=True, exist_ok=True)
        self.settings = TemporaryDirectory(prefix="octomate-srt-", dir="/tmp")
        if Path(self.settings.name).resolve().is_relative_to(self.host_path):
            self.settings.cleanup()
            self.settings = None
            raise HabitatError(
                "SRT policy must be stored outside owner-writable storage"
            )
        # Literal paths avoid interpreting punctuation in an owner's path as a glob.
        readable = [
            Path(path)
            for path in (
                "/System",
                "/usr",
                "/bin",
                "/sbin",
                "/dev",
                # Permit reading this symlink; its /private/etc target stays denied.
                "/etc",
                "/private/var/select",
                "/private/etc/localtime",
                "/private/etc/hosts",
            )
        ]
        roots = self.storage_roots
        if any(path.resolve() != path for path in roots):
            raise HabitatError("SRT storage roots must not be symlinks")
        readable.extend([*roots, *runtimes])
        for path in (*self.config.read_paths, *self.read_paths):
            readable.extend((path.absolute(), path.resolve()))
        if self.scratch is not None:
            readable.append(self.scratch)
        readable.extend(path.resolve() for path in self.state_paths)
        writable = [] if self.read_only else [str(path) for path in roots]
        writable.extend(str(path.resolve()) for path in self.state_paths)
        if self.scratch is not None or self.read_only:
            writable.extend(self.environment[key] for key in ("HOME", "TMPDIR"))
        network = {
            "allowedDomains": [],
            "deniedDomains": self.config.denied_domains,
            "strictAllowlist": False,
            "allowLocalBinding": False,
        }
        if reh_directory is not None:
            readable.append(reh_directory)
        if self.editor_runtime is not None or reh_directory is not None:
            state = self.editor_runtime or Path(self.settings.name).resolve() / "reh"
            state.mkdir(mode=0o700, exist_ok=self.editor_runtime is not None)
            readable.append(state)
            writable.append(str(state))
            network["allowUnixSockets"] = [str(state)]
            network["allowMachLookup"] = ["com.apple.FSEvents"]
        home = Path(self.environment["HOME"]).resolve()
        protected = [
            {"path": str(home / path), "literal": True}
            for path in sorted(self.protected_paths)
        ]
        policy = {
            "network": network,
            "allowPty": self.editor_runtime is not None or reh_directory is not None,
            "filesystem": {
                "denyRead": ["/", *protected],
                "allowRead": [
                    {"path": str(path), "literal": True}
                    for path in dict.fromkeys(readable)
                ],
                "allowWrite": [{"path": path, "literal": True} for path in writable],
                # SRT adds this shared temp directory even with an allowlist.
                "denyWrite": ["/tmp/claude", "/private/tmp/claude", *protected],
            },
        }
        (Path(self.settings.name) / "settings.json").write_text(json.dumps(policy))

    @asynccontextmanager
    async def resident(
        self,
        *command: str,
        workdir: str,
        env: dict[str, str] | None = None,
        stderr: Callable[[str], None] | None = None,
    ) -> AsyncGenerator[ByteStream]:
        if self.settings is None:
            raise HabitatError("Prepare the SRT habitat before starting a process")
        async with super().resident(
            *command,
            workdir=await self.resolve_workdir(workdir),
            env=self.environment | (env or {}),
            stderr=stderr,
        ) as stream:
            yield stream

    @asynccontextmanager
    async def bootstrap(
        self,
        *command: str,
        workdir: str,
        env: dict[str, str] | None = None,
        stderr: Callable[[str], None] | None = None,
    ) -> AsyncGenerator[SocketStream]:
        if self.settings is None or self.executable is None or self.node is None:
            raise HabitatError("Prepare the SRT habitat before starting a process")
        if not command:
            raise ValueError("Command must not be empty")
        cwd = await self.resolve_workdir(workdir)
        if self.editor_runtime is not None or self.config.reh_dir is not None:
            runtime = (
                self.editor_runtime
                or await anyio.Path(self.settings.name).resolve() / "reh"
            )
            env = {"XDG_RUNTIME_DIR": str(runtime)} | (env or {})
        parent, child = socket.socketpair()
        with parent, child:
            async with await SocketStream.from_socket(parent) as stream:
                process = await asyncio.create_subprocess_exec(
                    self.node,
                    "--input-type=module",
                    "-e",
                    self.launcher,
                    Path(self.executable).with_name("index.js").as_uri(),
                    str(Path(self.settings.name) / "settings.json"),
                    shlex.join(
                        [
                            "/usr/bin/env",
                            *(
                                f"{key}={value}"
                                for key, value in (
                                    self.environment | (env or {})
                                ).items()
                            ),
                            *command,
                        ]
                    ),
                    cwd=cwd,
                    env=self.environment | {"PATH": os.environ.get("PATH", os.defpath)},
                    stdin=child.fileno(),
                    stdout=child.fileno(),
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=True,
                )
                child.close()
                self.processes.add(process)
                if process.stderr is None:
                    raise RuntimeError("SRT stderr pipe was not opened")
                reader = asyncio.create_task(self.read_stderr(process.stderr, stderr))
                failed = False
                try:
                    yield stream
                except BaseException:
                    failed = True
                    raise
                finally:
                    await self.finish(stream, process, reader, failed=failed)

    async def finish(
        self,
        stream: SocketStream,
        process: asyncio.subprocess.Process,
        reader: asyncio.Task[bytes],
        *,
        failed: bool,
    ) -> None:
        """Close stdio, reap the resident, and preserve the caller's primary error."""
        with anyio.CancelScope(shield=True):
            await stream.aclose()
            if not failed:
                with anyio.move_on_after(2):
                    await process.wait()
            await self.reap(process)
            errors = await reader
            if process.returncode and (errors or not failed):
                logger.error(
                    "SRT process failed (exit %s): %s",
                    process.returncode,
                    errors.decode("utf-8", "replace"),
                )
            if process.returncode and not failed:
                raise HabitatError(
                    f"SRT process failed (exit {process.returncode}); check process stderr"
                )

    async def reap(self, process: asyncio.subprocess.Process) -> None:
        """Terminate the process group, including children left after the leader exits."""
        await self.signal_group(process, signal.SIGTERM)
        with anyio.move_on_after(2):
            await process.wait()
        await self.signal_group(process, signal.SIGKILL)
        await process.wait()
        self.processes.discard(process)

    async def signal_group(
        self, process: asyncio.subprocess.Process, signum: signal.Signals
    ) -> None:
        try:
            os.killpg(process.pid, signum)
        except ProcessLookupError:
            return
        except PermissionError:
            # Reap an exited leader before retrying; keep live or persistent denial visible.
            with anyio.move_on_after(2) as waiting:
                await process.wait()
            if waiting.cancel_called:
                raise
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signum)

    async def read_stderr(
        self, source: asyncio.StreamReader, callback: Callable[[str], None] | None
    ) -> bytes:
        errors: deque[bytes] = deque(maxlen=16)
        pending = b""
        while chunk := await source.read(4096):
            errors.append(chunk)
            if callback is None:
                continue
            *lines, pending = (pending + chunk).split(b"\n")
            for line in lines:
                callback(line.decode("utf-8", "replace").rstrip("\r"))
            if len(pending) >= 4096:
                callback(pending.decode("utf-8", "replace"))
                pending = b""
        if pending and callback is not None:
            callback(pending.decode("utf-8", "replace"))
        return b"".join(errors)

    async def stop(self) -> None:
        await self.stop_reh()
        for process in tuple(self.processes):
            await self.reap(process)
        if self.settings is not None:
            self.settings.cleanup()
            self.settings = None
        self.executable = None
        self.node = None
        self.launcher = ""
