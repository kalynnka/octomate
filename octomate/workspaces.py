"""Authenticated workspace RPC connections, owned by the core service."""

import asyncio
from collections.abc import AsyncIterator
from typing import Annotated
from urllib.parse import urlsplit

import anyio
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Security,
    WebSocket,
)
from pydantic import UUID7, ValidationError
from pydantic_ai.workspaces import WorkspaceUnavailableError

from octomate.auth import current_session, current_user
from octomate.dependencies import agent_habitat_managers, thread_manager
from octomate.habitat.base import HabitatError
from octomate.habitat.reh.client import (
    RehError,
    RpcValue,
    decode,
    encode,
    header_adapter,
)
from octomate.managers.habitat import HabitatManager
from octomate.managers.thread import ThreadManager
from octomate.schemas.auth import UserSession
from octomate.schemas.authorization import OAuthPrincipal
from octomate.schemas.user import User
from octomate.schemas.workspaces import Workspace
from octomate.schemas.workspaces.filesystem import WorkspaceFileSystem

workspace_router = APIRouter(
    prefix="/api/threads/{thread_id}/workspace", tags=["workspace"]
)


async def receive_workspace_frames(websocket: WebSocket) -> AsyncIterator[bytes]:
    """Yield validated binary frames until this socket disconnects."""
    while True:
        message = await websocket.receive()
        if message["type"] == "websocket.disconnect":
            return
        frame = message.get("bytes")
        if frame is None:
            await websocket.close(1003, "Workspace RPC requires binary frames")
            return
        if len(frame) > 9 * 1024 * 1024:
            await websocket.close(1009, "Workspace RPC frame is too large")
            return
        yield frame


async def send_workspace_frame(
    websocket: WebSocket, sending: asyncio.Lock, header: list[int], body: RpcValue
) -> None:
    async with sending:
        await websocket.send_bytes(encode([*header]) + encode(body))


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
    agent_id = thread.active_agent_tentacle_id
    habitat_manager = habitats.get(agent_id) if agent_id is not None else None
    if habitat_manager is None:
        raise HTTPException(409, "The thread has no available workspace agent")
    writable = isinstance(credential, UserSession) or "api:write" in credential.scopes
    await websocket.accept()
    pending: dict[int, asyncio.Task[None]] = {}
    sending = asyncio.Lock()

    async def call(
        request_id: int,
        channel: str,
        command: str,
        args: RpcValue,
        workspace: Workspace,
        filesystem: WorkspaceFileSystem,
    ) -> None:
        try:
            result: RpcValue
            if channel == "workspace" and command == "roots" and args is None:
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
            elif channel == "remoteFilesystem":
                if not writable and command not in {"stat", "readdir", "readFile"}:
                    raise PermissionError("Workspace writes require api:write")
                result = await filesystem.call(command, args)
            else:
                raise ValueError("Unsupported workspace channel or command")
            await send_workspace_frame(websocket, sending, [201, request_id], result)
        except (OSError, ValueError, RehError, WorkspaceUnavailableError) as error:
            await send_workspace_frame(
                websocket,
                sending,
                [202, request_id],
                {
                    "name": type(error).__name__,
                    "message": "Workspace operation failed"
                    if isinstance(
                        error,
                        (OSError, RehError, ValidationError, WorkspaceUnavailableError),
                    )
                    else str(error),
                },
            )

    def dispatch(
        frame: bytes,
        tasks: asyncio.TaskGroup,
        workspace: Workspace,
        filesystem: WorkspaceFileSystem,
    ) -> None:
        header, offset = decode(frame)
        body, end = decode(frame, offset)
        if end != len(frame):
            raise RehError("Trailing RPC frame data")
        match header_adapter.validate_python(header):
            case [100, int(request_id), str(channel), str(command)] if request_id >= 0:
                if request_id in pending or len(pending) >= 64:
                    raise RehError("Duplicate request ID or too many pending calls")
                task = tasks.create_task(
                    call(request_id, channel, command, body, workspace, filesystem)
                )
                pending[request_id] = task
                task.add_done_callback(
                    lambda finished, key=request_id: pending.pop(key, None)
                )
            case [101, int(request_id)]:
                if task := pending.get(request_id):
                    task.cancel()
            case _:
                raise RehError("Unsupported RPC message")

    outgoing, incoming = anyio.create_memory_object_stream[bytes](16)
    try:
        async with outgoing, incoming, anyio.create_task_group() as lifetime:

            async def session() -> None:
                async with (
                    habitat_manager.connect(thread, user.id) as (workspace, habitat),
                    asyncio.TaskGroup() as requests,
                ):
                    filesystem = await workspace.filesystem(habitat)
                    await send_workspace_frame(websocket, sending, [200], None)
                    try:
                        async for frame in incoming:
                            dispatch(frame, requests, workspace, filesystem)
                    finally:
                        for task in pending.values():
                            task.cancel()

            lifetime.start_soon(session)
            try:
                async for frame in receive_workspace_frames(websocket):
                    await outgoing.send(frame)
            finally:
                lifetime.cancel_scope.cancel()
    except* (HabitatError, RehError, OSError, ValueError):
        await websocket.close(1011, "Workspace connection failed")
