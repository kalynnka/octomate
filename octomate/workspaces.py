"""Authenticated workspace RPC and SSH connections, owned by the core service."""

import asyncio
import errno
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Annotated, Any, Literal, TypedDict
from urllib.parse import urlsplit

import anyio
import asyncssh
from anyio.abc import TaskGroup
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Request,
    Security,
    WebSocket,
    WebSocketDisconnect,
)
from pydantic import UUID7, JsonValue, ValidationError
from pydantic_ai.workspaces import WorkspaceUnavailableError
from starlette.websockets import WebSocketState

from octomate.auth import current_session, current_user
from octomate.dependencies import (
    agent_tentacles,
    channel_tentacles,
    habitat_manager,
    thread_manager,
    user_manager,
    workspace_manager,
)
from octomate.habitat import HabitatError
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
from octomate.managers.habitat import HabitatManager, HabitatPool
from octomate.managers.thread import ThreadManager
from octomate.managers.user import UserManager
from octomate.managers.workspaces import WorkspaceManager
from octomate.schemas.auth import UserSession
from octomate.schemas.authorization import OAuthPrincipal
from octomate.schemas.project import Project
from octomate.schemas.thread import Thread
from octomate.schemas.user import User
from octomate.schemas.workspaces import Workspace
from octomate.schemas.workspaces.filesystem import WorkspaceFileSystem
from octomate.schemas.workspaces.schema import (
    SearchRequest,
    attach_adapter,
)
from octomate.tentacles.agent import AgentTentacle
from octomate.tentacles.channel import ChannelTentacle
from octomate.tentacles.fastapi.base import FastapiTentacle

workspace_router = APIRouter(prefix="/api/workspace", tags=["workspace"])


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


async def select_habitat(
    target: Thread | Project,
    users: UserManager,
    habitats: HabitatManager,
    agents: dict[str, AgentTentacle[Any, Any]],
    *,
    entry_agent: str | None = None,
) -> HabitatPool:
    """Use the active thread agent or the project owner's preferred entry agent."""
    preferences = users.preference(await users.saved_preferences(target.owner_id))
    if isinstance(target, Thread):
        if target.kind == "native_thread":
            raise WorkspaceUnavailableError(
                "Files from external sessions are not available in Trunkline."
            )
        agent_id = target.active_agent_tentacle_id
        if agent_id is None:
            raise WorkspaceUnavailableError("This thread has no workspace agent.")
        agent = agents.get(agent_id)
        if agent is None:
            raise HabitatError("The workspace agent for this thread is unavailable.")
    else:
        agent_id = (
            preferences.get("agent")
            or entry_agent
            or next(iter(users.defaults["agents"]), None)
        )
        agent = agents.get(agent_id) if agent_id else None
        if agent is None:
            raise HabitatError(
                "The default agent is unavailable. Check your agent settings."
            )
    try:
        pool, _ = habitats.resolve(agent, preferences["agents"][agent.id]["habitat"])
    except ValueError as error:
        raise HabitatError(
            "The selected habitat is unavailable. Check your agent settings."
        ) from error
    return pool


async def remote_workspace(
    thread_id: UUID7,
    user: User,
    workspaces: WorkspaceManager,
    threads: ThreadManager,
    users: UserManager,
    habitats: HabitatManager,
    agents: dict[str, AgentTentacle[Any, Any]],
) -> tuple[Thread, HabitatPool]:
    try:
        thread = await workspaces.target(user.id, threads, thread_id=thread_id)
    except FileNotFoundError as error:
        raise HTTPException(404, str(error)) from error
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    if not isinstance(thread, Thread):
        raise HTTPException(409, "This thread has no managed workspace")
    if thread.project_id is None:
        raise HTTPException(
            409, "SSH access denied because no project is assigned to this chat."
        )
    try:
        pool = await select_habitat(thread, users, habitats, agents)
    except (WorkspaceUnavailableError, HabitatError) as error:
        raise HTTPException(409, str(error)) from error
    if not pool.managed:
        raise HTTPException(403, "Remote editor access is disabled for this workspace.")
    return thread, pool


class WorkspaceEditor(TypedDict):
    directory: str
    os: Literal["macOS", "linux"]


@workspace_router.post("/editor")
async def prepare_workspace_editor(
    request: Request,
    thread_id: UUID7,
    user: Annotated[User, Security(current_user, scopes=["api:read"])],
    workspaces: Annotated[WorkspaceManager, Depends(workspace_manager)],
    threads: Annotated[ThreadManager, Depends(thread_manager)],
    users: Annotated[UserManager, Depends(user_manager)],
    habitats: Annotated[HabitatManager, Depends(habitat_manager)],
    agents: Annotated[dict[str, AgentTentacle[Any, Any]], Depends(agent_tentacles)],
) -> WorkspaceEditor:
    """Resolve the owner's remote folder and platform before launching the editor."""
    if len(request.query_params.multi_items()) != 1:
        raise HTTPException(422, "Specify only one thread_id.")
    thread, pool = await remote_workspace(
        thread_id, user, workspaces, threads, users, habitats, agents
    )

    try:
        async with habitats.connect(pool.name, thread, user.id) as workspace:
            habitat = workspace.habitat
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
    workspaces: Annotated[WorkspaceManager, Depends(workspace_manager)],
    threads: Annotated[ThreadManager, Depends(thread_manager)],
    users: Annotated[UserManager, Depends(user_manager)],
    habitats: Annotated[HabitatManager, Depends(habitat_manager)],
    agents: Annotated[dict[str, AgentTentacle[Any, Any]], Depends(agent_tentacles)],
) -> None:
    """Relay one SSH connection from the owner's native proxy to guest stdio."""
    if len(websocket.query_params.multi_items()) != 1:
        raise HTTPException(422, "Specify only one thread_id.")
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
    thread, pool = await remote_workspace(
        thread_id, user, workspaces, threads, users, habitats, agents
    )

    await websocket.accept()
    close_code = 1000
    try:
        async with (
            habitats.connect_ssh(
                pool.name, thread, user.id, key.export_public_key().decode().strip()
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
    user: Annotated[User, Security(current_user, scopes=["api:read"])],
    workspaces: Annotated[WorkspaceManager, Depends(workspace_manager)],
    threads: Annotated[ThreadManager, Depends(thread_manager)],
    users: Annotated[UserManager, Depends(user_manager)],
    habitats: Annotated[HabitatManager, Depends(habitat_manager)],
    agents: Annotated[dict[str, AgentTentacle[Any, Any]], Depends(agent_tentacles)],
    channels: Annotated[
        dict[str, ChannelTentacle[Any, Any]], Depends(channel_tentacles)
    ],
    credential: Annotated[
        UserSession | OAuthPrincipal, Security(current_session, scopes=["api:read"])
    ],
    thread_id: UUID7 | None = None,
    project_id: UUID7 | None = None,
) -> None:
    """Open a thread workspace or a project root, with one target per session."""
    origin = websocket.headers.get("origin")
    if origin is not None:
        parsed = urlsplit(origin)
        expected_scheme = "https" if websocket.url.scheme == "wss" else "http"
        if parsed.scheme != expected_scheme or parsed.netloc != websocket.url.netloc:
            raise HTTPException(403, "Workspace connections require the same origin")
    if (thread_id is None) == (project_id is None) or len(
        websocket.query_params.multi_items()
    ) != 1:
        raise HTTPException(422, "Specify exactly one thread_id or project_id.")
    try:
        root = await workspaces.target(
            user.id, threads, thread_id=thread_id, project_id=project_id
        )
    except FileNotFoundError as error:
        raise HTTPException(404, str(error)) from error
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error

    await websocket.accept()
    web = next(
        (
            channel
            for channel in channels.values()
            if isinstance(channel, FastapiTentacle)
        ),
        None,
    )
    entry_agent = next(iter(web.agent_ids), None) if web else None
    try:
        pool = await select_habitat(
            root, users, habitats, agents, entry_agent=entry_agent
        )
    except WorkspaceUnavailableError as error:
        await websocket.close(4409, str(error))
        return
    except HabitatError as error:
        await websocket.close(4410, str(error))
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

    async def serve(session_id: int, target: Thread | Project) -> None:
        async with habitats.connect(pool.name, target, user.id) as workspace:
            filesystem = await workspace.filesystem()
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

    async def attach(session_id: int, body: RpcValue) -> None:
        try:
            target = await workspaces.target(
                user.id, threads, **attach_adapter.validate_python(body)
            )
            selected = await select_habitat(
                target, users, habitats, agents, entry_agent=entry_agent
            )
        except ValidationError:
            code, message = (
                "InvalidTarget",
                "Specify exactly one valid thread_id or project_id.",
            )
        except FileNotFoundError, PermissionError:
            code, message = "NoPermissions", "Cannot access this workspace."
        except WorkspaceUnavailableError as error:
            code, message = "NoWorkspace", str(error)
        except HabitatError as error:
            code, message = "AgentUnavailable", str(error)
        else:
            if selected.name == pool.name:
                await serve(session_id, target)
                return
            code, message = (
                "DifferentHabitat",
                "This workspace uses a different habitat.",
            )
        await send_workspace_frame(
            websocket, sending, [205, session_id], {"code": code, "message": message}
        )

    async def session(session_id: int, body: RpcValue = None) -> None:
        try:
            with sessions[session_id]:
                if session_id == 0:
                    await serve(0, root)
                else:
                    await attach(session_id, body)
        except* (
            HabitatError,
            RehError,
            WorkspaceUnavailableError,
            OSError,
            ValueError,
        ):
            if session_id == 0:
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
            case [104, int(session_id)] if session_id > 0:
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
                    websocket, pool.config.rpc_max_message_bytes
                ):
                    await outgoing.send(frame)
            finally:
                lifetime.cancel_scope.cancel()
    except* HabitatError, RehError, WorkspaceUnavailableError, OSError, ValueError:
        await websocket.close(1011, "Workspace connection failed")
