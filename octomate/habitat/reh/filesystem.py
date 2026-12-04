"""Typed access to Code-OSS's remoteFilesystem channel."""

from dataclasses import dataclass
from enum import IntFlag
from pathlib import PurePosixPath

from pydantic import BaseModel, JsonValue, TypeAdapter

from octomate.habitat.reh.client import RehClient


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


@dataclass
class RemoteFileSystem:
    """Upstream filesystem operations without executor request/response envelopes."""

    client: RehClient

    @staticmethod
    def resource(path: str) -> dict[str, JsonValue]:
        if not PurePosixPath(path).is_absolute():
            raise ValueError("Habitat filesystem paths must be absolute")
        return {"scheme": "vscode-remote", "authority": "octomate", "path": path}

    async def stat(self, path: str) -> FileStat:
        return FileStat.model_validate(
            await self.client.call("remoteFilesystem", "stat", [self.resource(path)])
        )

    async def realpath(self, path: str) -> str:
        return path_adapter.validate_python(
            await self.client.call(
                "remoteFilesystem", "realpath", [self.resource(path)]
            ),
            strict=True,
        )

    async def readdir(self, path: str) -> list[tuple[str, FileType]]:
        return directory_adapter.validate_python(
            await self.client.call("remoteFilesystem", "readdir", [self.resource(path)])
        )

    async def read_file(self, path: str) -> bytes:
        return bytes_adapter.validate_python(
            await self.client.call(
                "remoteFilesystem", "readFile", [self.resource(path)]
            ),
            strict=True,
        )

    async def write_file(
        self, path: str, content: bytes, *, create: bool, overwrite: bool
    ) -> None:
        await self.client.call(
            "remoteFilesystem",
            "writeFile",
            [self.resource(path), content, {"create": create, "overwrite": overwrite}],
        )

    async def mkdir(self, path: str) -> None:
        await self.client.call("remoteFilesystem", "mkdir", [self.resource(path)])

    async def delete(self, path: str, *, recursive: bool) -> None:
        await self.client.call(
            "remoteFilesystem",
            "delete",
            [
                self.resource(path),
                {"recursive": recursive, "useTrash": False, "atomic": False},
            ],
        )

    async def rename(self, source: str, target: str, *, overwrite: bool) -> None:
        await self.client.call(
            "remoteFilesystem",
            "rename",
            [self.resource(source), self.resource(target), {"overwrite": overwrite}],
        )

    async def copy(self, source: str, target: str, *, overwrite: bool) -> None:
        await self.client.call(
            "remoteFilesystem",
            "copy",
            [self.resource(source), self.resource(target), {"overwrite": overwrite}],
        )
