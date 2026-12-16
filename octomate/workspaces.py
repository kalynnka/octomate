"""Authenticated workspace RPC and SSH connections, owned by the core service."""

import asyncio
import errno
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Annotated, Literal, TypedDict
from urllib.parse import urlsplit
from uuid import UUID

import anyio
import asyncssh
from anyio.abc import TaskGroup
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Security,
    WebSocket,
    WebSocketDisconnect,
)
from pydantic import UUID7, JsonValue, validate_call
from pydantic_ai.workspaces import WorkspaceUnavailableError
from starlette.websockets import WebSocketState

from octomate.auth import current_session, current_user
from octomate.dependencies import agent_habitat_managers, thread_manager
from octomate.habitat.base import HabitatError
from octomate.habitat.reh.client import (
    RehCallError,
    RehError,
    RpcPayload,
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
from octomate.schemas.thread import Thread
from octomate.schemas.user import User
from octomate.schemas.workspaces import Workspace
from octomate.schemas.workspaces.filesystem import WorkspaceFileSystem
from octomate.schemas.workspaces.schema import SearchRequest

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
            await websocket.close(1003, "Workspace connections require binary frames")
            return
        if len(frame) > max_message_bytes:
            await websocket.close(1009, "Workspace frame is too large")
            return
        yield frame


async def send_workspace_frame(
    websocket: WebSocket, sending: asyncio.Lock, header: list[int], body: RpcPayload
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


def workspace_event(event: str, value: RpcPayload) -> RpcPayload:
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


async def owned_workspace_thread(
    threads: ThreadManager, thread_id: UUID7, user: User
) -> Thread:
    thread = await threads.get(thread_id, with_messages=False, user_id=user.id)
    if thread is None:
        raise HTTPException(404, "Thread not found")
    if thread.owner_id != user.id:
        raise HTTPException(403, "Only the thread owner may connect to its workspace")
    return thread


class WorkspaceEditor(TypedDict):
    directory: str
    os: Literal["macOS", "linux"]


@workspace_router.post("/editor")
async def prepare_workspace_editor(
    thread_id: UUID7,
    user: Annotated[User, Security(current_user, scopes=["api:read"])],
    threads: Annotated[ThreadManager, Depends(thread_manager)],
    habitats: Annotated[dict[str, HabitatManager], Depends(agent_habitat_managers)],
) -> WorkspaceEditor:
    """Resolve the owner's remote folder and platform before launching the editor."""
    thread = await owned_workspace_thread(threads, thread_id, user)
    agent_id = thread.active_agent_tentacle_id
    if thread.kind == "native_thread" or agent_id is None:
        raise HTTPException(409, "This thread has no managed workspace")
    if thread.project_id is None:
        raise HTTPException(
            409, "SSH access denied because no project is assigned to this chat."
        )
    manager = habitats.get(agent_id)
    if manager is None:
        raise HTTPException(409, "The workspace agent for this thread is unavailable.")
    if manager.config.provider == "native":
        raise HTTPException(403, "Remote editor access is disabled for this workspace.")

    try:
        async with manager.connect(thread, user.id) as (workspace, habitat):
            client = await habitat.rpc()
            environment = await client.environment()
            # Code-OSS OperatingSystem values describe the guest running REH.
            if environment.os not in (2, 3):
                raise HTTPException(
                    409, "Remote-SSH requires a macOS or Linux workspace."
                )
            return {
                "directory": str(habitat.path(workspace.volume) / workspace.directory),
                "os": "macOS" if environment.os == 2 else "linux",
            }
    except (HabitatError, RehError, WorkspaceUnavailableError, OSError) as error:
        raise HTTPException(
            503, "Could not prepare this workspace for the editor."
        ) from error


@workspace_router.websocket("/ssh")
async def connect_workspace_ssh(
    websocket: WebSocket,
    thread_id: UUID7,
    user: Annotated[User, Security(current_user, scopes=["habitat:ssh"])],
    threads: Annotated[ThreadManager, Depends(thread_manager)],
    habitats: Annotated[dict[str, HabitatManager], Depends(agent_habitat_managers)],
) -> None:
    """Relay one SSH connection from the owner's native proxy to guest stdio."""
    if "origin" in websocket.headers:
        raise HTTPException(403, "SSH requires a native client")
    public_key = websocket.headers.get("X-Octomate-SSH-Key", "")
    if not public_key.startswith("ssh-ed25519 ") or len(public_key) > 128:
        raise HTTPException(400, "Expected an Ed25519 public key")
    try:
        key = asyncssh.import_public_key(public_key)
    except asyncssh.KeyImportError as error:
        raise HTTPException(400, "Invalid SSH public key") from error
    key.set_comment(None)
    thread = await owned_workspace_thread(threads, thread_id, user)
    agent_id = thread.active_agent_tentacle_id
    if thread.kind == "native_thread" or agent_id is None:
        raise HTTPException(409, "This thread has no managed workspace")
    if thread.project_id is None:
        raise HTTPException(
            409, "SSH access denied because no project is assigned to this chat."
        )
    manager = habitats.get(agent_id)
    if manager is None:
        raise HTTPException(409, "The workspace agent for this thread is unavailable.")
    if manager.config.provider == "native":
        raise HTTPException(403, "Remote editor access is disabled for this workspace.")

    await websocket.accept()
    close_code = 1000
    try:
        async with (
            manager.connect_ssh(
                thread, user.id, key.export_public_key().decode().strip()
            ) as stream,
            anyio.create_task_group() as tasks,
        ):

            async def send() -> None:
                async for data in stream:
                    await websocket.send_bytes(data)
                tasks.cancel_scope.cancel()

            tasks.start_soon(send)
            async for frame in receive_workspace_frames(websocket, 65536):
                await stream.send(frame)
            tasks.cancel_scope.cancel()
    except* WebSocketDisconnect:
        pass
    except* (
        HabitatError,
        WorkspaceUnavailableError,
        OSError,
        anyio.BrokenResourceError,
    ):
        close_code = 1011
    if (
        websocket.client_state
        == websocket.application_state
        == WebSocketState.CONNECTED
    ):
        await websocket.close(close_code)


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
    thread = await owned_workspace_thread(threads, thread_id, user)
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
    # Request IDs are socket-wide. Session 0 uses the original four-field request header.
    pending: dict[int, anyio.CancelScope] = {}
    sessions: dict[int, anyio.CancelScope] = {}
    active: dict[int, tuple[Workspace, WorkspaceFileSystem, TaskGroup]] = {}
    ready = anyio.Event()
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
                    result = await filesystem.git_call(command, args)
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
            match channel, event:
                case "workspace", "search":
                    stream = filesystem.search(SearchRequest.model_validate(args))
                case "remoteFilesystem", _:
                    stream = filesystem.listen(event, args)
                case _:
                    raise ValueError("Unsupported workspace channel")
            async with aclosing(stream) as events:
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
                if event in {"readFileStream", "search"}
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

    async def serve(session_id: int, target: Thread) -> None:
        async with habitat_manager.connect(target, user.id) as (workspace, habitat):
            filesystem = await workspace.filesystem(habitat)
            filesystem.writable = writable
            try:
                async with anyio.create_task_group() as requests:
                    active[session_id] = workspace, filesystem, requests
                    header = [200, session_id] if session_id else [200]
                    await send_workspace_frame(websocket, sending, header, None)
                    ready.set()
                    await anyio.sleep_forever()
            finally:
                active.pop(session_id, None)
                await filesystem.aclose()

    @validate_call
    async def attach(session_id: int, target_id: UUID7) -> None:
        target = await threads.get(target_id, with_messages=False, user_id=user.id)
        if target is None or target.owner_id != user.id:
            code, message = "NoPermissions", "Cannot access this workspace."
        elif target.kind == "native_thread":
            code, message = (
                "NoWorkspace",
                "Files from external sessions are not available in Trunkline.",
            )
        elif target.active_agent_tentacle_id is None:
            code, message = "NoWorkspace", "This thread has no workspace agent."
        elif target.active_agent_tentacle_id not in habitats:
            code, message = (
                "AgentUnavailable",
                "The workspace agent for this thread is unavailable.",
            )
        elif habitats[target.active_agent_tentacle_id] is not habitat_manager:
            code, message = "DifferentHabitat", "This thread uses a different habitat."
        else:
            await serve(session_id, target)
            return
        await send_workspace_frame(
            websocket, sending, [205, session_id], {"code": code, "message": message}
        )

    async def session(session_id: int, target_id: str | None = None) -> None:
        try:
            with sessions[session_id]:
                if target_id is None:
                    await serve(0, thread)
                else:
                    await attach(session_id, UUID(target_id))
        except* (
            HabitatError,
            RehError,
            WorkspaceUnavailableError,
            OSError,
            ValueError,
        ):
            if target_id is None:
                raise
            await send_workspace_frame(
                websocket,
                sending,
                [205, session_id],
                {
                    "code": "Unavailable",
                    "message": "The server could not open this workspace.",
                },
            )
        finally:
            sessions.pop(session_id)

    def dispatch(frame: bytes, tasks: TaskGroup) -> None:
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
            case [104, int(session_id)] if session_id > 0 and isinstance(body, str):
                if session_id in sessions or len(sessions) >= 64:
                    raise RehError(
                        "Duplicate session ID or too many workspace sessions"
                    )
                sessions[session_id] = anyio.CancelScope()
                tasks.start_soon(session, session_id, body)
            case [105, int(session_id)]:
                active.pop(session_id, None)
                if scope := sessions.get(session_id):
                    scope.cancel()
            case [
                100 | 102 as kind,
                int(request_id),
                str(channel),
                str(command),
                *suffix,
            ] if request_id >= 0:
                session_id = suffix[0] if suffix else 0
                if (
                    len(suffix) > 1
                    or not isinstance(session_id, int)
                    or session_id not in active
                ):
                    raise RehError("Unknown workspace session")
                workspace, filesystem, requests = active[session_id]
                if request_id in pending or len(pending) >= 64:
                    raise RehError("Duplicate request ID or too many pending calls")
                scope = anyio.CancelScope()
                pending[request_id] = scope
                requests.start_soon(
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

    async def process_requests(tasks: TaskGroup) -> None:
        await ready.wait()
        async for frame in incoming:
            dispatch(frame, tasks)

    outgoing, incoming = anyio.create_memory_object_stream[bytes](16)
    try:
        async with outgoing, incoming, anyio.create_task_group() as lifetime:
            sessions[0] = anyio.CancelScope()
            lifetime.start_soon(session, 0)
            lifetime.start_soon(process_requests, lifetime)
            try:
                async for frame in receive_workspace_frames(
                    websocket, habitat_manager.config.rpc_max_message_bytes
                ):
                    await outgoing.send(frame)
            finally:
                lifetime.cancel_scope.cancel()
    except* (HabitatError, RehError, WorkspaceUnavailableError, OSError, ValueError):
        await websocket.close(1011, "Workspace connection failed")
