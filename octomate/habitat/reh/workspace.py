"""Workspace filesystem contracts over a habitat's remote host."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Literal

from anyio import CancelScope
from pydantic_ai.workspaces import FileEntry, Workspace, WorkspaceUnavailableError

from octomate.habitat.reh.commands import RemoteCommands
from octomate.habitat.reh.filesystem import FileType, OpenOptions, RemoteFileSystem

if TYPE_CHECKING:
    from octomate.habitat.base import ManagedHabitat


@dataclass
class RehFileStream:
    filesystem: RemoteFileSystem
    descriptor: int
    limit: int  # Payload budget after reserving room for the RPC envelope.
    position: int = 0

    async def read(self, size: int) -> bytes:
        length = min(size, self.limit)
        data, count = await self.filesystem.read(self.descriptor, self.position, length)
        if not 0 <= count <= min(length, len(data)):
            raise OSError("Invalid remote read count")
        self.position += count
        return data[:count]

    async def write(self, data: bytes) -> int:
        offset = 0
        while offset < len(data):
            chunk = data[offset : offset + self.limit]
            count = await self.filesystem.write(
                self.descriptor, self.position, chunk, 0, len(chunk)
            )
            if not 0 < count <= len(chunk):
                raise OSError("Invalid remote write count")
            self.position += count
            offset += count
        return offset


@dataclass
class RehWorkspaceBackend:
    habitat: ManagedHabitat
    cwd: str

    @asynccontextmanager
    async def connect(self) -> AsyncGenerator[RemoteFileSystem]:
        files = RemoteFileSystem(await self.habitat.rpc())
        try:
            directory = await files.stat(self.cwd)
        except (FileNotFoundError, NotADirectoryError) as error:
            raise WorkspaceUnavailableError(
                f"Workspace directory {self.cwd} does not exist"
            ) from error
        if not directory.type & FileType.DIRECTORY:
            raise WorkspaceUnavailableError(
                f"Workspace directory {self.cwd} is not a directory"
            )
        yield files

    async def working_dir(self) -> str:
        async with self.connect() as files:
            return await files.realpath(self.cwd)

    async def realpath(self, path: str) -> str:
        async with self.connect():
            return await self.habitat.realpath(path)

    @asynccontextmanager
    async def open(
        self, path: str, mode: Literal["rb", "xb"]
    ) -> AsyncGenerator[tuple[RehFileStream, int]]:
        """Yield the open file and its initial size in bytes."""
        async with self.connect() as files:
            limit = files.client.max_message_bytes - 1024
            if limit <= 0:
                raise ValueError("RPC message limit is too small for file transfers")
            size = 0
            if mode == "xb":
                # REH's create flag truncates existing files.
                try:
                    await files.stat(path)
                except FileNotFoundError:
                    pass
                else:
                    raise FileExistsError(path)
            else:
                info = await files.stat(path)
                if info.type != FileType.FILE:
                    raise OSError(f"not a regular file: {path!r}")
                size = info.size
            with CancelScope(shield=True) as scope:
                descriptor = await files.open(path, OpenOptions(create=mode == "xb"))
                try:
                    scope.shield = False
                    yield RehFileStream(files, descriptor, limit), size
                finally:
                    scope.shield = True
                    await files.close(descriptor)

    async def read_bytes(self, path: str) -> bytes:
        async with self.connect() as files:
            target = await self.habitat.realpath(path)
            return await files.read_file(target)

    async def write_bytes(self, path: str, data: bytes) -> None:
        async with self.connect() as files:
            target = await self.habitat.realpath(path)
            try:
                info = await files.stat(target)
            except FileNotFoundError:
                info = None
            if info is not None and info.type & FileType.DIRECTORY:
                raise IsADirectoryError(path)
            if info is not None and not info.type & FileType.FILE:
                raise OSError(f"not a regular file: {path!r}")
            try:
                await self.mkdir(files, str(PurePosixPath(target).parent))
            except FileExistsError as error:
                raise NotADirectoryError(path) from error
            await files.write_file(target, data, create=True, overwrite=True)

    async def stat(self, path: str) -> FileEntry:
        async with self.connect() as files:
            info = await files.stat(path)
            if info.type == FileType.SYMBOLIC_LINK:
                info = await files.stat(await files.realpath(path))
            is_dir = bool(info.type & FileType.DIRECTORY)
            return FileEntry(
                name=PurePosixPath(path).name,
                path=path,
                is_dir=is_dir,
                size=None if is_dir else info.size,
            )

    async def list_dir(self, path: str) -> list[FileEntry]:
        async with self.connect() as files:
            RemoteFileSystem.resource(path)
            # REH readdir drops looping symlinks; the workspace contract retains them.
            workspace = Workspace(
                RemoteCommands(
                    files.client, str(self.habitat.reh_directory / "node"), self.cwd
                )
            )
            return list(await workspace.list_dir(path))

    async def make_dir(self, path: str) -> None:
        async with self.connect() as files:
            await self.mkdir(files, path)

    async def mkdir(self, files: RemoteFileSystem, path: str) -> None:
        try:
            await files.mkdir(path)
        except FileExistsError:
            if not (await files.stat(path)).type & FileType.DIRECTORY:
                raise
        except FileNotFoundError:
            parent = str(PurePosixPath(path).parent)
            if parent == path:
                raise
            await self.mkdir(files, parent)
            await self.mkdir(files, path)

    async def remove(self, path: str) -> None:
        async with self.connect() as files:
            info = await files.stat(path)
            if info.type & FileType.SYMBOLIC_LINK:
                await files.delete(path, recursive=False)
                return
            target = await self.habitat.realpath(path)
            root = PurePosixPath(await files.realpath(self.cwd))
            if root.is_relative_to(target):
                raise ValueError("cannot remove the workspace root or its ancestor")
            await files.delete(target, recursive=bool(info.type & FileType.DIRECTORY))

    async def exists(self, path: str) -> bool:
        try:
            await self.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            return False
        return True
