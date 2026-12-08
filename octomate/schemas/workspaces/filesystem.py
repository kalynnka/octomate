"""A workspace's filesystem channel over local storage or habitat RPC."""

import os
import stat
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Literal

import anyio
from anyio import to_thread
from pydantic import UUID7, BaseModel, ConfigDict, Field, TypeAdapter
from pydantic_ai.workspaces import LocalWorkspaceBackend

from octomate.habitat.reh.client import RpcValue
from octomate.habitat.reh.filesystem import FileType, RemoteFileSystem

MAX_CONTENT_BYTES = 8 * 1024 * 1024


class WorkspaceResource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scheme: Literal["vscode-remote"]
    authority: Literal["octomate"]
    path: str = Field(
        description="Virtual absolute path: /<volume UUID>/<relative path>."
    )


class WriteOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    create: bool
    overwrite: bool


write_adapter = TypeAdapter(tuple[WorkspaceResource, bytes, WriteOptions])
volume_adapter = TypeAdapter(UUID7)


@dataclass
class WorkspaceFileSystem:
    backend: LocalWorkspaceBackend | RemoteFileSystem
    roots: dict[UUID7, str]  # Authorized working directories inside the habitat.

    async def resolve(
        self, resource: WorkspaceResource, *, create: bool = False
    ) -> str:
        path = PurePosixPath(resource.path)
        if not path.is_absolute() or ".." in path.parts or "\x00" in resource.path:
            raise PermissionError("Invalid workspace path")
        if len(path.parts) < 2:
            raise PermissionError("A workspace volume is required")
        volume_id = volume_adapter.validate_python(path.parts[1])
        if volume_id not in self.roots:
            raise PermissionError("Volume is not selected by this workspace")
        root = PurePosixPath(await self.backend.realpath(self.roots[volume_id]))
        target = root.joinpath(*path.parts[2:])
        try:
            resolved = PurePosixPath(await self.backend.realpath(str(target)))
        except FileNotFoundError:
            if not create:
                raise
            if isinstance(self.backend, RemoteFileSystem):
                try:
                    info = await self.backend.stat(str(target))
                except FileNotFoundError:
                    pass
                else:
                    if info.type & FileType.SYMBOLIC_LINK:
                        raise PermissionError(
                            "Cannot write through an unresolved symlink"
                        )
            resolved = (
                PurePosixPath(await self.backend.realpath(str(target.parent)))
                / target.name
            )
        if not resolved.is_relative_to(root):
            raise PermissionError("File is outside the workspace")
        return str(resolved)

    @staticmethod
    def local_write(path: str, content: bytes, options: WriteOptions) -> None:
        flags = os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW
        if options.create:
            flags |= os.O_CREAT
        if not options.overwrite:
            if not options.create:
                raise ValueError("Writing requires create or overwrite permission")
            flags |= os.O_EXCL
        descriptor = os.open(path, flags, 0o666)
        with os.fdopen(descriptor, "wb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Only regular files can be written")
            stream.write(content)
            stream.truncate()

    @staticmethod
    def local_entries(path: str) -> list[tuple[str, FileType]]:
        with os.scandir(path) as entries:
            return [
                (
                    entry.name,
                    FileType.SYMBOLIC_LINK
                    if entry.is_symlink()
                    else FileType.DIRECTORY
                    if entry.is_dir(follow_symlinks=False)
                    else FileType.FILE
                    if entry.is_file(follow_symlinks=False)
                    else FileType.UNKNOWN,
                )
                for entry in entries
            ]

    async def call(self, command: str, args: RpcValue) -> RpcValue:
        if not isinstance(args, list) or not args:
            raise ValueError("Filesystem arguments must contain a resource")
        resource = WorkspaceResource.model_validate(args[0])
        if command == "writeFile":
            resource, content, options = write_adapter.validate_python(args)
            if len(content) > MAX_CONTENT_BYTES:
                raise ValueError("File transfers are limited to 8 MiB")
            target = await self.resolve(resource, create=options.create)
            if isinstance(self.backend, RemoteFileSystem):
                await self.backend.write_file(
                    target, content, create=options.create, overwrite=options.overwrite
                )
            else:
                await to_thread.run_sync(self.local_write, target, content, options)
            return None
        if command not in {"stat", "readdir", "readFile"}:
            raise ValueError("Unsupported filesystem command")
        if len(args) != 1 and not (command == "readFile" and args[1:] == [{}]):
            raise ValueError("Unsupported filesystem options")
        target = await self.resolve(resource)
        if isinstance(self.backend, RemoteFileSystem):
            info = await self.backend.stat(target)
            kind, size, ctime, mtime = info.type, info.size, info.ctime, info.mtime
        else:
            local = await anyio.Path(target).stat()
            kind = (
                FileType.DIRECTORY
                if stat.S_ISDIR(local.st_mode)
                else FileType.FILE
                if stat.S_ISREG(local.st_mode)
                else FileType.UNKNOWN
            )
            size, ctime, mtime = (
                local.st_size,
                local.st_ctime * 1000,
                local.st_mtime * 1000,
            )
        if command == "stat":
            return {"type": int(kind), "size": size, "ctime": ctime, "mtime": mtime}
        if command == "readdir":
            entries = (
                await self.backend.readdir(target)
                if isinstance(self.backend, RemoteFileSystem)
                else await to_thread.run_sync(self.local_entries, target)
            )
            return [[name, int(kind)] for name, kind in entries]
        if not kind & FileType.FILE:
            raise ValueError("Only regular files can be read")
        if size > MAX_CONTENT_BYTES:
            raise ValueError("File transfers are limited to 8 MiB")
        content = (
            await self.backend.read_file(target)
            if isinstance(self.backend, RemoteFileSystem)
            else await self.backend.read_bytes(target)
        )
        if len(content) > MAX_CONTENT_BYTES:
            raise ValueError("File transfers are limited to 8 MiB")
        return content
