"""Authorized workspace access using the REH filesystem channel contract."""

import asyncio
import errno
import posixpath
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import anyio
from anyio.streams.buffered import BufferedByteReceiveStream
from pydantic import UUID7, JsonValue
from pydantic_ai.workspaces import WorkspaceOutputLimitError, WorkspaceUnavailableError
from pydantic_core import to_json
from uuid_utils.compat import uuid7

from octomate.habitat import reh
from octomate.habitat.base import Habitat
from octomate.habitat.reh.client import RehError, RpcValue, json_adapter
from octomate.habitat.reh.filesystem import (
    FileType,
    ReadOptions,
    ReadStreamOptions,
    RemoteFileSystem,
    file_errors,
)
from octomate.schemas.workspaces.schema import (
    RelativePattern,
    SearchComplete,
    SearchEvent,
    SearchRequest,
    WorkspaceResource,
    changes_args,
    chunk_write_adapter,
    close_adapter,
    diff_args,
    ignored_args,
    open_adapter,
    read_adapter,
    reference_adapter,
    search_event,
    stream_adapter,
    unwatch_adapter,
    update_args,
    validate_path,
    volume_adapter,
    watch_adapter,
    watch_session_adapter,
    write_adapter,
)

git_script = Path(reh.__file__).with_name("git.ts").read_text()
search_script = Path(reh.__file__).with_name("search.ts").read_text()


@dataclass
class FileHandle:
    descriptor: int
    writable: bool
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass
class WorkspaceFileSystem:
    habitat: Habitat
    backend: RemoteFileSystem
    roots: dict[UUID7, str]  # Authorized working directories inside the habitat.
    writable: bool = True
    max_message_bytes: int = 16 * 1024 * 1024
    worktree: bool = False
    handles: dict[int, FileHandle] = field(default_factory=dict, init=False)
    next_handle: int = field(default=0, init=False)
    watch_namespace: str = field(default_factory=lambda: str(uuid7()), init=False)
    watches: set[tuple[str, str | int]] = field(default_factory=set, init=False)
    changes: set[str] = field(default_factory=set, init=False)

    async def resolve(
        self,
        resource: WorkspaceResource,
        *,
        create: bool = False,
        metadata: bool = False,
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
            if not create and not metadata:
                raise
            resolved = (
                PurePosixPath(await self.backend.realpath(str(target.parent)))
                / target.name
            )
            if create:
                try:
                    info = await self.backend.stat(str(target))
                except FileNotFoundError:
                    info = None
                if info is not None and info.type & FileType.SYMBOLIC_LINK:
                    raise PermissionError(
                        "Cannot write through an unresolved symlink"
                    ) from None
        if not resolved.is_relative_to(root):
            raise PermissionError("File is outside the workspace")
        return str(target if metadata else resolved)

    def virtual_path(self, path: str) -> str:
        target = PurePosixPath(path)
        for volume_id, directory in self.roots.items():
            root = PurePosixPath(directory)
            if target.is_relative_to(root):
                return f"/{volume_id}/{target.relative_to(root)}".removesuffix("/.")
        raise PermissionError("File is outside the workspace")

    async def reference(self, args: RpcValue) -> WorkspaceResource:
        """Map an agent path, or a link relative to a preview directory, to a selected volume."""
        path, base = reference_adapter.validate_python(args)
        if not path or "\x00" in path:
            raise ValueError("A file path is required")
        if base is not None and not path.startswith("/"):
            resource = base.model_copy(
                update={"path": posixpath.normpath(f"{base.path}/{path}")}
            )
        else:
            directory = next(iter(self.roots.values()))
            physical = posixpath.normpath(posixpath.join(directory, path))
            resource = WorkspaceResource(
                scheme="vscode-remote",
                authority="octomate",
                path=self.virtual_path(physical),
            )
        await self.resolve(resource)
        return resource

    def require_write(self) -> None:
        if not self.writable:
            raise PermissionError("Workspace writes require api:write")

    def physical_pattern(self, pattern: str) -> str:
        if not pattern.startswith("/"):
            return pattern
        volume, _, suffix = pattern.removeprefix("/").partition("/")
        volume_id = volume_adapter.validate_python(volume)
        if volume_id not in self.roots:
            raise PermissionError("Volume is not selected by this workspace")
        return str(PurePosixPath(self.roots[volume_id]) / suffix)

    async def call(self, command: str, args: RpcValue) -> RpcValue:
        if command in {"read", "write", "close"}:
            return await self.handle_call(command, args)
        if command in {"watch", "unwatch"}:
            return await self.watch_call(command, args)
        if not isinstance(args, list) or not args:
            raise ValueError("Filesystem arguments must contain a resource")
        resource = WorkspaceResource.model_validate(args[0])
        if command == "mkdir":
            self.require_write()
            if len(args) != 1:
                raise ValueError("Unsupported mkdir arguments")
            target = await self.resolve(resource, create=True)
            await self.backend.mkdir(target)
            return None
        if command == "writeFile":
            self.require_write()
            resource, content, options = write_adapter.validate_python(args)
            target = await self.resolve(resource, create=options.create)
            await self.backend.call(
                command,
                [self.backend.resource(target), content, options.model_dump()],
            )
            return None
        if command == "open":
            resource, options = open_adapter.validate_python(args)
            if options.create:
                self.require_write()
            elif options.append or options.unlock:
                raise ValueError("Read-only open cannot append or unlock")
            target = await self.resolve(resource, create=options.create)
            with anyio.CancelScope(shield=True):
                descriptor = await self.backend.open(target, options)
                self.next_handle += 1
                self.handles[self.next_handle] = FileHandle(descriptor, options.create)
            return self.next_handle
        if command not in {"stat", "readdir", "readFile", "realpath"}:
            raise ValueError("Unsupported filesystem command")
        if len(args) > (2 if command == "readFile" else 1):
            raise ValueError("Unsupported filesystem arguments")
        target = await self.resolve(resource, metadata=command == "stat")
        if command == "realpath":
            return self.virtual_path(target)
        if command == "stat":
            info = await self.backend.stat(target)
            result: dict[str, JsonValue] = {
                "workspacePath": self.physical_pattern(resource.path),
                "type": int(info.type),
                "size": info.size,
                "ctime": info.ctime,
                "mtime": info.mtime,
            }
            if info.permissions is not None:
                result["permissions"] = info.permissions
            return result
        if command == "readdir":
            return [
                [name, int(kind)] for name, kind in await self.backend.readdir(target)
            ]
        options = ReadOptions.model_validate(
            args[1] if len(args) == 2 and args[1] is not None else {}
        )
        if (await self.backend.stat(target)).size > self.max_message_bytes - 1024:
            raise OSError(
                file_errors["EntryTooLarge"],
                "Use streamed or chunked reads for this file",
            )
        content = await self.backend.read_file(target, options)
        if len(content) > self.max_message_bytes - 1024:
            raise OSError(
                file_errors["EntryTooLarge"], "File exceeds the RPC message limit"
            )
        return content

    async def handle_call(self, command: str, args: RpcValue) -> RpcValue:
        if not isinstance(args, list) or not args:
            raise ValueError("File handle is required")
        (key,) = close_adapter.validate_python(args[:1])
        handle = self.handles.get(key)
        if handle is None:
            raise PermissionError("File handle does not belong to this connection")
        async with handle.lock:
            if self.handles.get(key) is not handle:
                raise ValueError("File handle is closed")
            if command == "close":
                close_adapter.validate_python(args)
                with anyio.CancelScope(shield=True):
                    await self.backend.close(handle.descriptor)
                    del self.handles[key]
                return None
            if command == "read":
                _, position, length = read_adapter.validate_python(args)
                if length > self.max_message_bytes - 1024:
                    raise ValueError(
                        "Read exceeds the RPC message limit; request smaller chunks"
                    )
                content, count = await self.backend.read(
                    handle.descriptor, position, length
                )
                return [content, count]
            self.require_write()
            if not handle.writable:
                raise PermissionError("File handle was opened read-only")
            _, position, content, offset, length = chunk_write_adapter.validate_python(
                args
            )
            if offset + length > len(content):
                raise ValueError("Write range exceeds the supplied buffer")
            return await self.backend.write(
                handle.descriptor, position, content, offset, length
            )

    async def git_call(self, command: str, args: RpcValue) -> RpcValue:
        match command:
            case "changes":
                (volume,) = changes_args.validate_python(args)
                request = "null"
            case "ignored":
                volume, directory = ignored_args.validate_python(args)
                if directory != ".":
                    validate_path(directory)
                request = json_adapter.dump_json({"directory": directory}).decode()
            case "diff":
                volume, diff = diff_args.validate_python(args)
                diff.validate_paths()
                request = diff.model_dump_json()
            case "update":
                self.require_write()
                volume, update = update_args.validate_python(args)
                update.validate_paths()
                request = update.model_dump_json()
                if len(request.encode()) > 120 * 1024:
                    raise OSError(
                        errno.EFBIG, "Git selection exceeds the argument limit"
                    )
            case _:
                raise ValueError("Unsupported Git command")
        if volume not in self.roots:
            raise PermissionError("Volume is not selected by this workspace")
        limit = min(2**20, self.max_message_bytes // 4)
        try:
            result = await self.habitat.run(
                [
                    str(self.habitat.reh_directory / "node"),
                    "--input-type=module-typescript",
                    "-e",
                    git_script,
                    "--",
                    "worktree" if self.worktree else "root",
                    request,
                    str(limit),
                ],
                workdir=self.roots[volume],
                timeout=15,
            )
        except WorkspaceOutputLimitError as error:
            raise OSError(errno.EFBIG, "Git output exceeds the review limit") from error
        match result.exit_code:
            case 0 if len(result.stdout.encode()) <= limit:
                return json_adapter.validate_json(result.stdout)
            case 0 | 3:
                raise OSError(errno.EFBIG, "Git output exceeds the review limit")
            case 2:
                raise PermissionError("Unsupported repository or file")
            case _:
                raise WorkspaceUnavailableError("Git review failed")

    async def listen(self, event: str, args: RpcValue) -> AsyncGenerator[RpcValue]:
        if event == "readFileStream":
            resource, options = stream_adapter.validate_python(args)
            target = await self.resolve(resource)
            async with aclosing(self.read_stream(target, options)) as stream:
                async for value in stream:
                    yield value
            return
        if event != "fileChange":
            raise ValueError("Unsupported filesystem event")
        (session,) = watch_session_adapter.validate_python(args)
        if session in self.changes:
            raise ValueError("File change listener already exists")
        self.changes.add(session)
        try:
            async with self.backend.client.listen(
                "remoteFilesystem",
                "fileChange",
                [f"{self.watch_namespace}:{session}"],
                capacity=64,
            ) as events:
                async for value in events:
                    yield self.map_changes(value)
        finally:
            self.changes.remove(session)
            requests = [
                request
                for watched_session, request in self.watches
                if watched_session == session
            ]
            with anyio.CancelScope(shield=True):
                for request in requests:
                    await self.watch_call("unwatch", [session, request])

    def map_changes(self, value: RpcValue) -> RpcValue:
        if isinstance(value, str):
            return "Workspace watcher failed"
        if not isinstance(value, list):
            raise RehError("Invalid file change event")
        changes: list[RpcValue] = []
        for item in value:
            if not isinstance(item, dict) or not isinstance(item.get("resource"), dict):
                raise RehError("Invalid file change resource")
            resource = WorkspaceResource.model_validate(item["resource"])
            resource.path = self.virtual_path(resource.path)
            changes.append({**item, "resource": resource.model_dump()})
        return changes

    async def read_stream(
        self, target: str, options: ReadStreamOptions
    ) -> AsyncGenerator[RpcValue]:
        async with self.backend.client.listen(
            "remoteFilesystem",
            "readFileStream",
            [self.backend.resource(target), options.model_dump(exclude_none=True)],
            capacity=16,
        ) as events:
            value = await anext(events)
            while isinstance(value, bytes):
                yield value
                value = await anext(events)
            yield value

    async def search(self, request: SearchRequest) -> AsyncGenerator[SearchEvent]:
        directory = self.habitat.reh_directory
        node = str(directory / "node")
        command = (node, "--input-type=module-typescript", "-e", search_script)
        async with self.backend.client.connect(
            node,
            command,
            workdir=str(directory),
            env=None,
            env_allowlist=(),
            stderr=None,
        ) as process:
            await process.send(to_json({"roots": self.roots, "request": request}))
            await process.send_eof()
            reader = BufferedByteReceiveStream(process)
            while True:
                try:
                    line = await reader.receive_until(b"\n", 65536)
                except (anyio.IncompleteRead, anyio.DelimiterNotFound) as error:
                    raise RehError("Incomplete workspace search response") from error
                event = search_event.validate_json(line)
                if isinstance(event, SearchComplete):
                    break
                yield event
        yield event

    async def watch_call(self, command: str, args: RpcValue) -> None:
        if command == "unwatch":
            session, request = unwatch_adapter.validate_python(args)
            key = (session, request)
            if key not in self.watches:
                return
            with anyio.CancelScope(shield=True):
                await self.backend.call(
                    command, [f"{self.watch_namespace}:{session}", request]
                )
                self.watches.remove(key)
            return
        session, request, resource, options = watch_adapter.validate_python(args)
        if session not in self.changes:
            raise ValueError("Subscribe to fileChange before watching")
        if (session, request) in self.watches:
            raise ValueError("Watch request already exists")
        target = await self.resolve(resource)
        options.excludes = [
            self.physical_pattern(pattern) for pattern in options.excludes
        ]
        if options.includes is not None:
            for index, pattern in enumerate(options.includes):
                if isinstance(pattern, RelativePattern):
                    pattern.base = await self.resolve(
                        resource.model_copy(update={"path": pattern.base})
                    )
                else:
                    options.includes[index] = self.physical_pattern(pattern)
        with anyio.CancelScope(shield=True):
            await self.backend.call(
                command,
                [
                    f"{self.watch_namespace}:{session}",
                    request,
                    self.backend.resource(target),
                    options.model_dump(exclude_none=True),
                ],
            )
            self.watches.add((session, request))
            # The listener may have closed while REH was registering the watch.
            if session not in self.changes:
                await self.watch_call("unwatch", [session, request])

    async def aclose(self) -> None:
        with anyio.CancelScope(shield=True):
            for session, request in list(self.watches):
                await self.watch_call("unwatch", [session, request])
            async with asyncio.TaskGroup() as tasks:
                for handle in self.handles.values():
                    tasks.create_task(self.backend.close(handle.descriptor))
            self.handles.clear()
