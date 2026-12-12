"""Authenticated workspace RPC connections, owned by the core service."""

import asyncio
import errno
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Annotated
from urllib.parse import urlsplit

import anyio
from anyio.abc import TaskGroup
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Security,
    WebSocket,
)
from pydantic import UUID7, JsonValue
from pydantic_ai.workspaces import WorkspaceUnavailableError

from octomate.auth import current_session, current_user
from octomate.dependencies import agent_habitat_managers, thread_manager
from octomate.habitat.base import HabitatError
from octomate.habitat.reh.client import (
    RehCallError,
    RehError,
    RpcValue,
    decode,
    encode,
    header_adapter,
)
from octomate.habitat.reh.filesystem import file_errors
from octomate.managers.habitat import HabitatManager
from octomate.managers.thread import ThreadManager
from octomate.schemas.auth import UserSession
from octomate.schemas.authorization import OAuthPrincipal
from octomate.schemas.user import User
from octomate.schemas.workspaces import Workspace
from octomate.schemas.workspaces.filesystem import WorkspaceFileSystem
from octomate.schemas.workspaces.git import git_call

workspace_router = APIRouter(
    prefix="/api/threads/{thread_id}/workspace", tags=["workspace"]
)


async def receive_workspace_frames(
    websocket: WebSocket, max_message_bytes: int
) -> AsyncIterator[bytes]:
    """Yield validated binary frames until this socket disconnects."""
    while True:
        message = await websocket.receive()
        if message["type"] == "websocket.disconnect":
            return
        frame = message.get("bytes")
        if frame is None:
            await websocket.close(1003, "Workspace RPC requires binary frames")
            return
        if len(frame) > max_message_bytes:
            await websocket.close(1009, "Workspace RPC frame is too large")
            return
        yield frame


async def send_workspace_frame(
    websocket: WebSocket, sending: asyncio.Lock, header: list[int], body: RpcValue
) -> None:
    async with sending:
        await websocket.send_bytes(encode([*header]) + encode(body))


def workspace_failure(error: Exception) -> dict[str, JsonValue]:
    """Preserve filesystem codes without sending host paths or provider output."""
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, RehCallError):
            code = cause.name.removesuffix(" (FileSystemError)")
            if code in file_errors:
                return {"name": cause.name, "code": code, "message": code}
        cause = cause.__cause__
    if isinstance(error, PermissionError):
        code = "NoPermissions"
    elif isinstance(error, FileNotFoundError):
        code = "EntryNotFound"
    elif isinstance(error, FileExistsError):
        code = "EntryExists"
    elif isinstance(error, IsADirectoryError):
        code = "EntryIsADirectory"
    elif isinstance(error, NotADirectoryError):
        code = "EntryNotADirectory"
    elif isinstance(error, OSError) and error.errno == errno.EFBIG:
        code = "EntryTooLarge"
    elif isinstance(
        error, (HabitatError, RehError, WorkspaceUnavailableError, TimeoutError)
    ):
        code = "Unavailable"
    else:
        code = "Unknown"
    return {"name": f"{code} (FileSystemError)", "code": code, "message": code}


def workspace_event(event: str, value: RpcValue) -> RpcValue:
    if event != "readFileStream" or not isinstance(value, dict):
        return value
    name, code = value.get("name"), value.get("code")
    if not isinstance(code, str) and isinstance(name, str):
        code = name.removesuffix(" (FileSystemError)")
    if not isinstance(code, str) or code not in file_errors:
        code = "Unknown"
    failure: dict[str, JsonValue] = {
        "name": f"{code} (FileSystemError)",
        "code": code,
        "message": code,
    }
    return failure


@workspace_router.websocket("/rpc")
async def connect_workspace(
    websocket: WebSocket,
    thread_id: UUID7,
    user: Annotated[User, Security(current_user, scopes=["api:read"])],
    threads: Annotated[ThreadManager, Depends(thread_manager)],
    habitats: Annotated[dict[str, HabitatManager], Depends(agent_habitat_managers)],
    credential: Annotated[
        UserSession | OAuthPrincipal, Security(current_session, scopes=["api:read"])
    ],
) -> None:
    """Hold workspace access until disconnect; operations share one binary IPC stream."""
    origin = websocket.headers.get("origin")
    if origin is not None:
        parsed = urlsplit(origin)
        expected_scheme = "https" if websocket.url.scheme == "wss" else "http"
        if parsed.scheme != expected_scheme or parsed.netloc != websocket.url.netloc:
            raise HTTPException(403, "Workspace connections require the same origin")
    thread = await threads.get(thread_id, with_messages=False, user_id=user.id)
    if thread is None:
        raise HTTPException(404, "Thread not found")
    if thread.owner_id != user.id:
        raise HTTPException(403, "Only the thread owner may connect to its workspace")
    # Browsers hide HTTP denial details, so send workspace reasons after authorization.
    await websocket.accept()
    if thread.kind == "native_thread":
        await websocket.close(
            4409, "Files from external sessions are not available in Trunkline."
        )
        return
    agent_id = thread.active_agent_tentacle_id
    if agent_id is None:
        await websocket.close(4409, "This thread has no workspace agent.")
        return
    habitat_manager = habitats.get(agent_id)
    if habitat_manager is None:
        await websocket.close(
            4410, "The workspace agent for this thread is unavailable."
        )
        return
    writable = isinstance(credential, UserSession) or "api:write" in credential.scopes
    pending: dict[int, anyio.CancelScope] = {}
    sending = asyncio.Lock()
    initialized = False

    async def call(
        request_id: int,
        channel: str,
        command: str,
        args: RpcValue,
        workspace: Workspace,
        filesystem: WorkspaceFileSystem,
    ) -> None:
        result: RpcValue = None
        try:
            match channel, command, args:
                case "workspace", "roots", None:
                    projects = workspace.projects
                    result = [
                        {
                            "scheme": "vscode-remote",
                            "authority": "octomate",
                            "path": f"/{volume.id}",
                            "name": projects[index].name if projects else "Workspace",
                        }
                        for index, volume in enumerate(
                            [workspace.volume, *workspace.additional_volumes]
                        )
                    ]
                case "workspace", "resolve", _:
                    resource = await filesystem.reference(args)
                    result = resource.model_dump(mode="json")
                case "git", _, _:
                    result = await git_call(
                        filesystem, command, args, worktree=workspace.worktree
                    )
                case "remoteFilesystem", _, _:
                    result = await filesystem.call(command, args)
                case _:
                    raise ValueError("Unsupported workspace channel or command")
            await send_workspace_frame(websocket, sending, [201, request_id], result)
        except asyncio.CancelledError:
            if (
                channel == "remoteFilesystem"
                and command == "open"
                and isinstance(result, int)
            ):
                with anyio.CancelScope(shield=True):
                    await filesystem.call("close", [result])
            raise
        except (
            OSError,
            ValueError,
            RehError,
            HabitatError,
            WorkspaceUnavailableError,
        ) as error:
            await send_workspace_frame(
                websocket, sending, [202, request_id], workspace_failure(error)
            )

    async def listen(
        request_id: int,
        channel: str,
        event: str,
        args: RpcValue,
        filesystem: WorkspaceFileSystem,
    ) -> None:
        try:
            if channel != "remoteFilesystem":
                raise ValueError("Unsupported workspace channel")
            async with aclosing(filesystem.listen(event, args)) as events:
                async for value in events:
                    await send_workspace_frame(
                        websocket,
                        sending,
                        [204, request_id],
                        workspace_event(event, value),
                    )
        except (
            OSError,
            ValueError,
            RehError,
            HabitatError,
            WorkspaceUnavailableError,
        ) as error:
            failure: RpcValue = (
                workspace_failure(error)
                if event == "readFileStream"
                else "Workspace watcher failed"
            )
            await send_workspace_frame(websocket, sending, [204, request_id], failure)

    async def request(
        scope: anyio.CancelScope,
        kind: int,
        request_id: int,
        channel: str,
        command: str,
        body: RpcValue,
        workspace: Workspace,
        filesystem: WorkspaceFileSystem,
    ) -> None:
        try:
            with scope:
                if kind == 100:
                    await call(
                        request_id, channel, command, body, workspace, filesystem
                    )
                else:
                    await listen(request_id, channel, command, body, filesystem)
        finally:
            pending.pop(request_id, None)

    def dispatch(
        frame: bytes,
        tasks: TaskGroup,
        workspace: Workspace,
        filesystem: WorkspaceFileSystem,
    ) -> None:
        nonlocal initialized
        header, offset = decode(frame)
        if not initialized and isinstance(header, (dict, str)) and offset == len(frame):
            initialized = True
            return
        initialized = True
        body, end = decode(frame, offset)
        if end != len(frame):
            raise RehError("Trailing RPC frame data")
        match header_adapter.validate_python(header):
            case [100 | 102 as kind, int(request_id), str(channel), str(command)] if (
                request_id >= 0
            ):
                if request_id in pending or len(pending) >= 64:
                    raise RehError("Duplicate request ID or too many pending calls")
                scope = anyio.CancelScope()
                pending[request_id] = scope
                tasks.start_soon(
                    request,
                    scope,
                    kind,
                    request_id,
                    channel,
                    command,
                    body,
                    workspace,
                    filesystem,
                )
            case [200]:
                return
            case [101 | 103, int(request_id)]:
                if scope := pending.get(request_id):
                    scope.cancel()
            case _:
                raise RehError("Unsupported RPC message")

    async def process_requests(
        workspace: Workspace, filesystem: WorkspaceFileSystem
    ) -> None:
        async with anyio.create_task_group() as requests:
            try:
                async for frame in incoming:
                    dispatch(frame, requests, workspace, filesystem)
            finally:
                for scope in pending.values():
                    scope.cancel()

    outgoing, incoming = anyio.create_memory_object_stream[bytes](16)
    try:
        async with outgoing, incoming, anyio.create_task_group() as lifetime:

            async def session() -> None:
                async with (
                    habitat_manager.connect(thread, user.id) as (workspace, habitat),
                ):
                    filesystem = await workspace.filesystem(habitat)
                    filesystem.writable = writable
                    await send_workspace_frame(websocket, sending, [200], None)
                    try:
                        await process_requests(workspace, filesystem)
                    finally:
                        await filesystem.aclose()

            lifetime.start_soon(session)
            try:
                async for frame in receive_workspace_frames(
                    websocket, habitat_manager.config.rpc_max_message_bytes
                ):
                    await outgoing.send(frame)
            finally:
                lifetime.cancel_scope.cancel()
    except* (HabitatError, RehError, WorkspaceUnavailableError, OSError, ValueError):
        await websocket.close(1011, "Workspace connection failed")
