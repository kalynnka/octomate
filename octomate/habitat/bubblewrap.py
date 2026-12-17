"""Project-scoped Linux execution for workspace agents."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import socket
import sys
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import ClassVar

import anyio
from anyio.abc import SocketStream
from pydantic import UUID7
from pydantic_ai.workspaces import CommandResult, WorkspaceCommand

from octomate.config.habitat import BubblewrapHabitatConfig
from octomate.habitat.base import HabitatError, RehPaths, WorkspaceHabitat
from octomate.habitat.local import LocalWorkspaceBackend
from octomate.schemas.volumes import Volume

logger = logging.getLogger(__name__)
SHUTDOWN_TIMEOUT = 10.0


@dataclass(kw_only=True)
class BubblewrapHabitat(WorkspaceHabitat):
    """Keep the harness on core and expose only the project to its executor."""

    os_sandbox: ClassVar[bool] = False
    config: BubblewrapHabitatConfig
    project_id: UUID7
    keep_alive: bool
    runtime: TemporaryDirectory[str] | None = None
    server: asyncio.subprocess.Process | None = None
    read_only: bool = False
    thread_attachments: Path | None = None
    read_paths: tuple[Path, ...] = ()

    @property
    def id(self) -> str:
        return f"bubblewrap-{self.user_id.hex}-{self.project_id.hex}"

    @property
    def root(self) -> Path:
        return self.host_path / "projects" / str(self.project_id)

    @property
    def reh_directory(self) -> PurePosixPath:
        if self.config.reh_dir is None:
            raise HabitatError("Install VSCodium REH for Bubblewrap file browsing")
        return PurePosixPath(self.config.reh_dir.resolve())

    @property
    def reh_workdir(self) -> PurePosixPath:
        return PurePosixPath(self.root)

    async def prepare_reh(self) -> RehPaths:
        if self.runtime is None:
            raise HabitatError("Bubblewrap is not running")
        runtime = Path(self.runtime.name) / "reh"
        runtime.mkdir(exist_ok=True)
        return RehPaths(runtime=PurePosixPath(runtime), socket=runtime / "rpc.sock")

    async def prepare(self, *volumes: Volume) -> None:
        for volume in volumes:
            if volume.owner_id != self.user_id:
                raise HabitatError("Project volumes must belong to the owner")
            key = self.mount_key(volume)
            if key == "home":
                await asyncio.to_thread(self.prepare_profile, volume)
                self.mounts["home"] = PurePosixPath(self.host_home)
            elif key == "environments":
                self.mounts["environments"] = PurePosixPath(volume.path) / str(
                    self.project_id
                )
            elif key == "attachments":
                self.mounts["attachments"] = PurePosixPath(volume.path)
            elif volume.path == self.root:
                if self.keep_alive and self.runtime is None:
                    await self.resources.enter_async_context(volume())
                self.mounts["working"][volume.id] = PurePosixPath(self.root)
            else:
                raise HabitatError("Unexpected project volume")
        await self.start()

    async def start_runtime(self) -> None:
        if self.runtime is not None:
            if self.server is not None and self.server.returncode is not None:
                raise HabitatError(
                    "Project tmux stopped. Release the workspace before retrying."
                )
            return
        if sys.platform != "linux" or not shutil.which("bwrap"):
            raise HabitatError("Install bubblewrap on Linux to run this project")
        self.runtime = TemporaryDirectory(prefix="octo-bwrap-", dir="/tmp")
        if self.keep_alive:
            (Path(self.runtime.name) / "tmux").mkdir()
            self.server = await asyncio.create_subprocess_exec(
                *self.launch(self.root, {}),
                "--ro-bind",
                str(Path(__file__).with_name("bubblewrap_init.py")),
                "/init.py",
                "/usr/bin/python3",
                "-I",
                "-B",
                "/init.py",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
            )
            self.resources.push_async_callback(self.stop_server)
            endpoint = (
                Path(self.runtime.name) / "tmux" / f"tmux-{os.getuid()}" / "default"
            )
            async with asyncio.timeout(5):
                while not endpoint.is_socket():
                    if self.server.returncode is not None:
                        raise HabitatError("Could not start the project's tmux server")
                    await asyncio.sleep(0.02)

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
    ) -> AsyncGenerator[BubblewrapHabitat]:
        if (
            not (await anyio.Path(cwd).resolve()).is_relative_to(self.root)
            or state_paths
            or required_credentials
        ):
            raise HabitatError("Unsupported project scope")
        scoped = replace(self, read_only=read_only, read_paths=read_paths)
        attachments = self.mounts["attachments"]
        for directory in additional_dirs:
            if directory == self.mounts["environments"]:
                continue
            if attachments is None or directory.parent != attachments:
                raise HabitatError(
                    "Additional projects are not available inside Bubblewrap"
                )
            scoped.thread_attachments = directory
        yield scoped

    def command_prefix(self) -> list[str]:
        raise HabitatError("Bubblewrap requires a scoped workspace executor")

    def launch(self, cwd: Path, env: Mapping[str, str]) -> list[str]:
        if self.runtime is None or not cwd.resolve().is_relative_to(self.root):
            raise HabitatError(
                "Bubblewrap requires a working directory inside the project"
            )
        args = [
            "bwrap",
            "--unshare-all",
            "--die-with-parent",
            "--new-session",
            "--clearenv",
            "--ro-bind",
            "/usr",
            "/usr",
            "--symlink",
            "usr/lib",
            "/lib",
            "--symlink",
            "usr/lib64",
            "/lib64",
            "--symlink",
            "usr/bin",
            "/bin",
            "--ro-bind",
            "/etc/ld.so.cache",
            "/etc/ld.so.cache",
            "--dev",
            "/dev",
            "--proc",
            "/proc",
            "--tmpfs",
            "/tmp",
            "--dir",
            "/home/sandbox",
            "--chdir",
            str(cwd),
        ]
        for binary in self.read_paths:
            args.extend(["--ro-bind", str(binary), str(binary)])
        directories = [self.root]
        environments = self.mounts["environments"]
        if environments:
            directories.append(Path(environments))
        if self.thread_attachments:
            directories.append(self.thread_attachments)
        for directory in directories:
            if directory.resolve() != directory or not directory.is_relative_to(
                self.host_path
            ):
                raise HabitatError("Unsafe project mount")
            directory.mkdir(exist_ok=True, parents=True)
            args.extend(
                [
                    "--ro-bind" if self.read_only else "--bind",
                    str(directory),
                    str(directory),
                ]
            )
        for device in self.config.devices:
            if device.resolve() != device or not device.is_char_device():
                raise HabitatError(f"Unavailable character device: {device}")
            args.extend(["--dev-bind", str(device), str(device)])
        for mount in self.config.read_only_mounts:
            if mount.source.resolve() != mount.source or not mount.source.is_dir():
                raise HabitatError(f"Unavailable read-only directory: {mount.source}")
            if any(
                mount.target.is_relative_to(path) or path.is_relative_to(mount.target)
                for path in (*directories, *self.read_paths)
            ):
                raise HabitatError("Read-only mount conflicts with workspace storage")
            args.extend(["--ro-bind", str(mount.source), str(mount.target)])
        settings = (
            self.config.environment
            | super().environment
            | dict(env)
            | {
                "HOME": "/home/sandbox",
                "TMPDIR": "/tmp",
                "PATH": "/usr/bin:/bin",
                "LANG": "C.UTF-8",
            }
        )
        if self.keep_alive and not self.read_only:
            args.extend(
                ["--bind", str(Path(self.runtime.name) / "tmux"), "/run/octomate"]
            )
            settings["TMUX_TMPDIR"] = "/run/octomate"
        for key, value in settings.items():
            args.extend(["--setenv", key, value])
        return args

    @asynccontextmanager
    async def resident(
        self,
        *command: str,
        workdir: str,
        env: dict[str, str] | None = None,
        stderr: Callable[[str], None] | None = None,
    ) -> AsyncGenerator[SocketStream]:
        args = self.launch(Path(workdir), env or {})
        if self.config.reh_dir and command[0] == str(self.reh_directory / "node"):
            runtime = (await self.prepare_reh()).runtime
            args.extend(
                [
                    "--ro-bind",
                    str(self.reh_directory),
                    str(self.reh_directory),
                    "--bind",
                    str(runtime),
                    str(runtime),
                ]
            )
        parent, child = socket.socketpair()
        with parent, child:
            async with await SocketStream.from_socket(parent) as stream:
                process = await asyncio.create_subprocess_exec(
                    *args,
                    *command,
                    stdin=child.fileno(),
                    stdout=child.fileno(),
                )
                child.close()
                try:
                    yield stream
                finally:
                    if process.returncode is None:
                        process.kill()
                    with anyio.CancelScope(shield=True):
                        await process.wait()

    bootstrap = resident

    async def run(
        self,
        command: WorkspaceCommand,
        *,
        workdir: str,
        shell: bool = False,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> CommandResult:
        if isinstance(command, str) != shell:
            raise ValueError("Only shell commands take a string")
        argv = ["/bin/sh", "-c", command] if isinstance(command, str) else list(command)
        return await LocalWorkspaceBackend(workdir).run(
            [*self.launch(Path(workdir), env or {}), *argv], timeout=timeout
        )

    async def stop_server(self) -> None:
        server = self.server
        if server is None:
            return
        with anyio.CancelScope(shield=True):
            try:
                if server.stdin is not None:
                    server.stdin.close()
                with anyio.move_on_after(SHUTDOWN_TIMEOUT):
                    await server.wait()
            finally:
                if server.returncode is None:
                    logger.warning(
                        "Forcing shutdown of Bubblewrap project %s", self.project_id
                    )
                    with suppress(ProcessLookupError):
                        server.kill()
                await server.wait()
                self.server = None

    async def stop(self) -> None:
        await self.stop_reh()
        await self.stop_server()
        if self.runtime is not None:
            await asyncio.to_thread(self.runtime.cleanup)
            self.runtime = None
