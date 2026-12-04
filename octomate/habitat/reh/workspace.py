"""Workspace filesystem contracts over a habitat's remote host."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from pydantic_ai.workspaces import FileEntry, Workspace, WorkspaceUnavailableError

from octomate.habitat.reh.commands import RemoteCommands
from octomate.habitat.reh.filesystem import FileType, RemoteFileSystem

if TYPE_CHECKING:
    from octomate.habitat.base import ManagedHabitat


@dataclass
class WorkspaceFileSystem:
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
