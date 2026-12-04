"""Typed access to Code-OSS's remoteFilesystem channel."""

import errno
from dataclasses import dataclass
from enum import IntFlag
from pathlib import PurePosixPath

from pydantic import BaseModel, JsonValue, TypeAdapter

from octomate.habitat.reh.client import RehCallError, RehClient, RpcValue


class FileType(IntFlag):
    UNKNOWN = 0
    FILE = 1
    DIRECTORY = 2
    SYMBOLIC_LINK = 64


class FileStat(BaseModel):
    """Metadata returned by remoteFilesystem.stat; timestamps are milliseconds."""

    type: FileType
    ctime: float
    mtime: float
    size: int
    permissions: int | None = None


directory_adapter = TypeAdapter(list[tuple[str, FileType]])
bytes_adapter = TypeAdapter(bytes)
path_adapter = TypeAdapter(str)
file_errors: dict[str, int] = {
    "EntryNotFound": errno.ENOENT,
    "EntryExists": errno.EEXIST,
    "EntryIsADirectory": errno.EISDIR,
    "EntryNotADirectory": errno.ENOTDIR,
    "NoPermissions": errno.EACCES,
    "EntryWriteLocked": errno.EACCES,
}


@dataclass
class RemoteFileSystem:
    """Upstream filesystem operations without executor request/response envelopes."""

    client: RehClient

    async def call(self, command: str, args: list[RpcValue]) -> RpcValue:
        try:
            return await self.client.call("remoteFilesystem", command, args)
        except RehCallError as error:
            if not error.name.endswith(" (FileSystemError)"):
                raise
            code = file_errors.get(
                error.name.removesuffix(" (FileSystemError)"), errno.EIO
            )
            raise OSError(code, str(error)) from error

    @staticmethod
    def resource(path: str) -> dict[str, JsonValue]:
        if not PurePosixPath(path).is_absolute():
            raise ValueError("Habitat filesystem paths must be absolute")
        return {"scheme": "vscode-remote", "authority": "octomate", "path": path}

    async def stat(self, path: str) -> FileStat:
        return FileStat.model_validate(await self.call("stat", [self.resource(path)]))

    async def realpath(self, path: str) -> str:
        return path_adapter.validate_python(
            await self.call("realpath", [self.resource(path)]),
            strict=True,
        )

    async def readdir(self, path: str) -> list[tuple[str, FileType]]:
        return directory_adapter.validate_python(
            await self.call("readdir", [self.resource(path)])
        )

    async def read_file(self, path: str) -> bytes:
        return bytes_adapter.validate_python(
            await self.call("readFile", [self.resource(path), {"atomic": True}]),
            strict=True,
        )

    async def write_file(
        self, path: str, content: bytes, *, create: bool, overwrite: bool
    ) -> None:
        await self.call(
            "writeFile",
            [self.resource(path), content, {"create": create, "overwrite": overwrite}],
        )

    async def mkdir(self, path: str) -> None:
        await self.call("mkdir", [self.resource(path)])

    async def delete(self, path: str, *, recursive: bool) -> None:
        await self.call(
            "delete",
            [
                self.resource(path),
                {"recursive": recursive, "useTrash": False, "atomic": False},
            ],
        )

    async def rename(self, source: str, target: str, *, overwrite: bool) -> None:
        await self.call(
            "rename",
            [self.resource(source), self.resource(target), {"overwrite": overwrite}],
        )

    async def copy(self, source: str, target: str, *, overwrite: bool) -> None:
        await self.call(
            "copy",
            [self.resource(source), self.resource(target), {"overwrite": overwrite}],
        )
