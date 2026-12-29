"""DSH Remote operations, connection lifecycle and session event routing."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from types import TracebackType
from typing import TYPE_CHECKING, Self
from uuid import uuid4

import anyio
import httpx2
from octomate_protocol.deepseek import ErrResult, RpcError, RpcResult
from pydantic import UUID7, JsonValue, TypeAdapter
from pydantic_ai.exceptions import AgentRunError
from pydantic_ai.messages import BinaryContent
from websockets.asyncio.client import ClientConnection
from websockets.exceptions import ConnectionClosed

from octomate.config.agents import DeepseekConfig
from octomate.events import (
    ActionBatchAnsweredEvent,
    ActionBatchEvent,
)
from octomate.habitat import ManagedHabitat, NativeHabitat
from octomate.habitat.base import Habitat
from octomate.managers.commands import CommandManager
from octomate.providers import ProviderRegistry
from octomate.tentacles.agent import AgentInk
from octomate.types.json import JsonObject
from tentacles.deepseek.catalog import (
    DeepseekCommandDescriptor,
    command_descriptors_adapter,
)
from tentacles.deepseek.client import DeepseekApiClient
from tentacles.deepseek.process import DeepseekProcess
from tentacles.deepseek.schema import DeepseekMcpConnection
from tentacles.deepseek.wire import (
    ApprovalRequestedFrame,
    CommandExecutionValue,
    PermissionCatalog,
    QuestionRequestedFrame,
    RemoteCancellation,
    RemoteNotification,
    SessionAssistantFrame,
    SessionCreateValue,
    SessionEventFrame,
    SessionProjectionsValue,
    SessionPromptValue,
    StreamErrorFrame,
    UploadReceipt,
)
from tentacles.deepseek.wire import (
    ModelCatalog as DeepseekModelCatalog,
)

if TYPE_CHECKING:
    from openai import AsyncOpenAI
    from pydantic_ai.providers import Provider

logger = logging.getLogger(__name__)
upload_result_adapter = TypeAdapter(RpcResult)

type TurnFrame = (
    SessionEventFrame
    | SessionAssistantFrame
    | StreamErrorFrame
    | ActionBatchEvent
    | ActionBatchAnsweredEvent
)

type InteractionHandler = Callable[
    [ApprovalRequestedFrame | QuestionRequestedFrame],
    Coroutine[None, None, RpcResult | None],
]


@dataclass
class DeepseekConnection:
    """Own Remote transport; receive decisions and invalidation callbacks per start."""

    client: DeepseekApiClient
    provider: Provider[AsyncOpenAI] | None = field(default=None, repr=False)
    mux_socket: ClientConnection | None = field(default=None, init=False)
    mux_task: asyncio.Task[None] | None = field(default=None, init=False)
    closing: bool = field(default=False, init=False)
    subscribers: dict[str, asyncio.Queue[TurnFrame]] = field(
        default_factory=dict, init=False
    )
    interaction_tasks: dict[str, asyncio.Task[None]] = field(
        default_factory=dict, init=False
    )

    async def __aenter__(self) -> Self:
        self.closing = False
        await self.client.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        self.closing = True
        if self.mux_task is not None:
            self.mux_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.mux_task
            self.mux_task = None
        if self.mux_socket is not None:
            with contextlib.suppress(Exception):
                await self.mux_socket.close()
            self.mux_socket = None
        tasks = list(self.interaction_tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.interaction_tasks.clear()
        await self.client.__aexit__(exc_type, exc_value, traceback)

    @property
    def running(self) -> bool:
        return self.mux_task is not None and not self.mux_task.done()

    async def start(
        self,
        *,
        answer_interaction: InteractionHandler,
        commands: CommandManager | None = None,
        agent_id: str = "deepseek",
    ) -> None:
        """Open the event stream after the tentacle starts and authenticates DSH."""
        self.mux_socket = await self.client.open_mux()
        self.mux_task = asyncio.create_task(
            self.pump_mux(
                self.mux_socket,
                answer_interaction=answer_interaction,
                commands=commands,
                agent_id=agent_id,
            )
        )

    async def subscribe(self, session_id: str) -> asyncio.Queue[TurnFrame]:
        """Register the event queue before asking DSH to follow the session."""
        socket = self.mux_socket
        if socket is None:
            raise AgentRunError("dsh Remote socket is not connected")
        queue: asyncio.Queue[TurnFrame] = asyncio.Queue()
        self.subscribers[session_id] = queue
        try:
            await self.client.follow(socket, session_id)
        except BaseException:
            self.subscribers.pop(session_id, None)
            raise
        return queue

    async def unsubscribe(self, session_id: str) -> None:
        """Release the session queue and stop its native subscription."""
        self.subscribers.pop(session_id, None)
        socket = self.mux_socket
        if socket is None:
            raise AgentRunError("dsh Remote socket is not connected")
        await self.client.unfollow(socket, session_id)

    async def pump_mux(
        self,
        socket: ClientConnection,
        *,
        answer_interaction: InteractionHandler,
        commands: CommandManager | None = None,
        agent_id: str = "deepseek",
    ) -> None:
        """Route session frames and interactions from the shared Remote stream.

        A disconnected stream fails its active subscribers; there is no reconnect.
        """
        try:
            async for rpc_id, frame in self.client.mux_frames(socket):
                if (
                    isinstance(frame, RemoteNotification)
                    and frame.event == "commands/change"
                ):
                    if commands is not None:
                        commands.invalidate(agent_id=agent_id)
                elif isinstance(
                    frame, SessionEventFrame | SessionAssistantFrame | StreamErrorFrame
                ):
                    self.route_session_frame(frame)
                elif isinstance(frame, ApprovalRequestedFrame | QuestionRequestedFrame):
                    task = asyncio.create_task(
                        self.respond(
                            rpc_id, frame, answer_interaction=answer_interaction
                        )
                    )
                    self.interaction_tasks[rpc_id] = task
                    task.add_done_callback(
                        lambda done, event_id=rpc_id: self.interaction_tasks.pop(
                            event_id, None
                        )
                    )
                elif (
                    isinstance(frame, RemoteCancellation)
                    and (pending := self.interaction_tasks.get(frame.event_id))
                    is not None
                ):
                    pending.cancel()
        except ConnectionClosed:
            pass
        except Exception:
            logger.exception("dsh Remote stream failed")
        finally:
            if commands is not None:
                commands.invalidate(agent_id=agent_id)
            if not self.closing:
                self.route_session_frame(
                    StreamErrorFrame(
                        type="stream/error",
                        error=RpcError(
                            code="internal", message="dsh event stream closed"
                        ),
                    )
                )

    def route_session_frame(
        self, frame: SessionEventFrame | SessionAssistantFrame | StreamErrorFrame
    ) -> None:
        """Deliver to the addressed session, or broadcast a connection-wide error."""
        session_id = frame.session_id
        if session_id is None:
            for queue in self.subscribers.values():
                queue.put_nowait(frame)
            return
        queue = self.subscribers.get(session_id)
        if queue is not None:
            queue.put_nowait(frame)

    async def respond(
        self,
        rpc_id: str,
        frame: ApprovalRequestedFrame | QuestionRequestedFrame,
        *,
        answer_interaction: InteractionHandler,
    ) -> None:
        """Send a tentacle's decision and fail its run if DSH rejects the reply."""
        result = await answer_interaction(frame)
        receipt = await self.client.respond(rpc_id, result)
        if receipt.accepted:
            return
        message = f"dsh rejected the {frame.type} response: {receipt.reason}"
        logger.error("session %s: %s", frame.session_id, message)
        self.route_session_frame(
            StreamErrorFrame(
                type="stream/error",
                session_id=frame.session_id,
                error=RpcError(code="interaction-reply-failed", message=message),
            )
        )

    async def remote(self, method: str, params: JsonObject) -> JsonValue:
        """Invoke a DSH Remote RPC and raise `AgentRunError` on business failures."""
        result = await self.client.remote(method, params)
        if isinstance(result, ErrResult):
            raise AgentRunError(
                f"dsh {method} failed: {result.error.message} ({result.error.code})"
            )
        return result.value

    async def models_catalog(self) -> DeepseekModelCatalog:
        return DeepseekModelCatalog.model_validate(
            await self.remote("models/catalog", {})
        )

    async def permission_catalog(self) -> PermissionCatalog:
        return PermissionCatalog.model_validate(
            await self.remote("permissionPresets/catalog", {})
        )

    async def session_title(self, session_id: str) -> str | None:
        value = await self.remote(
            "session/projections", {"request": {"sessionId": session_id}}
        )
        if value is None:
            return None
        return SessionProjectionsValue.model_validate(value).values.title

    async def create_session(self, *, cwd: str, agent_preset: str | None = None) -> str:
        payload: JsonObject = {"cwd": cwd}
        if agent_preset is not None:
            payload["agentPreset"] = agent_preset
        created = SessionCreateValue.model_validate(
            await self.remote("session/create", {"request": payload})
        )
        return created.session_id

    async def prompt_session(
        self, session_id: str, content: list[JsonValue]
    ) -> SessionPromptValue:
        return SessionPromptValue.model_validate(
            await self.remote(
                "session/prompt",
                {
                    "request": {
                        "sessionId": session_id,
                        "requestId": str(uuid4()),
                        "mode": "queue",
                        "content": content,
                    }
                },
            )
        )

    async def cancel_session(self, session_id: str) -> None:
        await self.remote("session/cancel", {"request": {"sessionId": session_id}})

    async def list_commands(self, session_id: str) -> list[DeepseekCommandDescriptor]:
        """Inspect the exact receiving agent without creating or prompting a session."""
        return command_descriptors_adapter.validate_python(
            await self.remote("commands/list", {"agentId": session_id})
        )

    async def set_permission_mode(self, session_id: str, mode: str) -> None:
        """Switch the session's sandbox and approval preset without opening a turn."""
        execution = await self.execute_command(session_id, f"/permission {mode}")
        if execution is None:
            raise AgentRunError(
                f"dsh has no /permission command, so the run's posture ({mode}) cannot be set"
            )
        if execution.result.kind == "error":
            raise AgentRunError(
                f"dsh refused /permission {mode}: {execution.result.text}"
            )

    async def select_model(
        self,
        session_id: str,
        model: str,
        *,
        reasoning_effort: str | None = None,
    ) -> None:
        """Apply the selected provider/model and optional native reasoning effort."""
        provider, separator, model_id = model.partition(":")
        if not separator:
            raise ValueError("A DeepSeek model selection must include its provider")
        if self.provider is not None:
            provider = "deepseek-official"
        payload: JsonObject = {
            "sessionId": session_id,
            "provider": provider,
            "model": model_id,
        }
        if reasoning_effort is not None:
            payload["reasoningEffort"] = reasoning_effort
        await self.remote("session/selectModel", {"request": payload})

    async def execute_command(
        self, session_id: str, line: str
    ) -> CommandExecutionValue | None:
        """Submit an exact command line without attachments.

        None means no command matched. Matched success and command errors retain
        their native outcome and lifecycle identity; Remote failures raise.
        """
        value = await self.remote(
            "commands/execute",
            {"agentId": session_id, "line": line, "submittedAttachments": []},
        )
        if value is None:
            return None
        return CommandExecutionValue.model_validate(value)


@dataclass
class DeepseekInk(AgentInk):
    """Pool of owned DSH Web connections, one per habitat plus core discovery."""

    agent_id: str
    config: DeepseekConfig = field(repr=False)
    providers: ProviderRegistry = field(repr=False)
    commands: CommandManager = field(repr=False)
    handler: InteractionHandler = field(repr=False)
    connections: dict[str, DeepseekConnection] = field(default_factory=dict, init=False)
    processes: dict[str, DeepseekProcess] = field(default_factory=dict, init=False)
    sessions: dict[str, DeepseekConnection] = field(default_factory=dict, init=False)
    started: bool = field(default=False, init=False)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)

    @staticmethod
    async def prepare_prompt(
        client: DeepseekApiClient,
        session_id: str,
        text: str,
        images: list[BinaryContent],
    ) -> list[JsonValue]:
        """Upload images to the session; older servers accept inline base64 instead."""
        content: list[JsonValue] = [{"type": "text", "text": text}] if text else []
        for image in images:
            if not image.is_image:
                raise ValueError("DSH inline attachments must be images")
            response = await client.http_client.post(
                "/api/session/uploadFileBinary",
                params={"sessionId": session_id, "mediaType": image.media_type},
                content=image.data,
                headers={"Content-Type": "application/octet-stream"},
            )
            if response.status_code == 404:
                content.append(
                    {
                        "type": "image",
                        "mediaType": image.media_type,
                        "data": image.base64,
                    }
                )
                continue
            response.raise_for_status()
            result = upload_result_adapter.validate_json(response.content)
            if isinstance(result, ErrResult):
                raise AgentRunError(
                    f"DSH attachment upload failed: {result.error.code}: {result.error.message}"
                )
            receipt = UploadReceipt.model_validate(result.value)
            content.append({"type": "file", "receiptId": receipt.receipt_id})
        return content

    async def __aenter__(self) -> Self:
        self.started = True
        try:
            await self.acquire()
        except BaseException:
            self.started = False
            raise
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        self.started = False
        for name in list(self.connections):
            await self.close(name)
        self.sessions.clear()

    async def close(self, name: str) -> None:
        connection = self.connections.pop(name, None)
        process = self.processes.pop(name, None)
        with anyio.CancelScope(shield=True):
            try:
                if connection is not None:
                    await connection.__aexit__()
            finally:
                if process is not None:
                    await process.stop()

    async def acquire(
        self,
        habitat: Habitat | None = None,
        *,
        home: Path | PurePosixPath | None = None,
        env: dict[str, str] | None = None,
        cwd: str | None = None,
        additional_dirs: tuple[str, ...] = (),
        tmp_dir: PurePosixPath | None = None,
        session_id: str | None = None,
        conversation_id: UUID7 | None = None,
        provider: Provider[AsyncOpenAI] | None = None,
        mcp: DeepseekMcpConnection | None = None,
    ) -> DeepseekConnection:
        """Select core discovery or the runtime owned by the prepared habitat."""
        if not self.started:
            raise RuntimeError(
                "DeepseekTentacle.run requires the tentacle to be entered"
            )
        if habitat is None and session_id is not None:
            connection = self.sessions.get(session_id)
            if connection is None or not connection.running:
                raise AgentRunError("DSH session has no active habitat connection")
            return connection
        if mcp is not None and (home is None or conversation_id != mcp.conversation_id):
            raise ValueError("DSH MCP requires its conversation's owned home")
        if tmp_dir is not None:
            additional_dirs = (*additional_dirs, str(tmp_dir))
            if habitat is not None and habitat.mode != "workspace":
                env = {**(env or {}), "TMPDIR": str(tmp_dir)}
        if home is not None:
            env = {**(env or {}), "DSH_HOME": str(home / ".dsh")}
        name = (
            f"{habitat.id}:{habitat.mode}"
            if isinstance(habitat, ManagedHabitat)
            else "core"
        )
        if conversation_id is not None and (
            home is not None or provider is not None or additional_dirs
        ):
            name = f"{name}:{conversation_id}"
        async with self.lock:
            previous = self.sessions.get(session_id) if session_id else None
            if (
                previous is not None
                and previous.running
                and previous is not self.connections.get(name)
            ):
                if previous.subscribers:
                    raise ValueError(
                        "Cannot move an active DSH session between habitats"
                    )
                if conversation_id is None:
                    raise ValueError("DSH session is already open in another habitat")
                previous_name = next(
                    key for key, value in self.connections.items() if value is previous
                )
                await self.close(previous_name)
            connection = self.connections.get(name)
            if connection is not None and (
                connection.provider is not provider
                or (
                    cwd is not None
                    and (
                        self.processes[name].additional_dirs != additional_dirs
                        or self.processes[name].tmp_dir != tmp_dir
                    )
                )
                or (
                    cwd is not None
                    and habitat is not None
                    and habitat.mode == "workspace"
                    and self.processes[name].cwd != cwd
                )
                or (mcp is not None and self.processes[name].mcp != mcp)
            ):
                if connection.subscribers:
                    raise ValueError(
                        "Cannot change provider, workspace or MCP identity during an active DSH turn"
                    )
                await self.close(name)
                connection = None
            if connection is None:
                connection = await self.open(
                    name,
                    habitat,
                    env,
                    cwd=cwd,
                    additional_dirs=additional_dirs,
                    tmp_dir=tmp_dir,
                    provider=provider,
                    mcp=mcp,
                )
            elif not connection.running:
                raise AgentRunError("DSH event stream is closed")
            if session_id is not None:
                previous = self.sessions.get(session_id)
                if (
                    previous is not None
                    and previous is not connection
                    and previous.running
                ):
                    raise ValueError("DSH session is already open in another habitat")
                self.sessions[session_id] = connection
            return connection

    async def open(
        self,
        name: str,
        habitat: Habitat | None,
        env: dict[str, str] | None,
        *,
        cwd: str | None = None,
        additional_dirs: tuple[str, ...] = (),
        tmp_dir: PurePosixPath | None = None,
        provider: Provider[AsyncOpenAI] | None = None,
        mcp: DeepseekMcpConnection | None = None,
    ) -> DeepseekConnection:
        if isinstance(habitat, ManagedHabitat):
            if env is None:
                raise ValueError("A DSH habitat connection requires its environment")
        config = self.config
        settings_home: Path | None = None
        match habitat:
            case NativeHabitat():
                settings_home = habitat.host_profiles.get(self.agent_id)
                default_home = settings_home or config.native.dsh_home
            case ManagedHabitat():
                default_home = config.native.dsh_home
            case _:
                default_home = (
                    config.profile_path
                    if config.host_provider
                    else config.native.dsh_home
                )
        dsh_home = (
            Path(env["DSH_HOME"])
            if env is not None and "DSH_HOME" in env
            else default_home
        )
        process = DeepseekProcess(
            executable="dsh"
            if isinstance(habitat, ManagedHabitat) and habitat.mode == "hosted"
            else config.native.executable,
            port=config.native.port if name == "core" else 0,
            extra_args=list(config.extra_args),
            dsh_home=dsh_home,
            settings_home=settings_home,
            ready_timeout=config.ready_timeout,
            browser_url=config.browser_url,
            habitat=habitat if isinstance(habitat, ManagedHabitat) else None,
            cwd=cwd,
            additional_dirs=additional_dirs,
            tmp_dir=tmp_dir,
            env=env or {},
            provider=provider,
            mcp=mcp,
        )
        endpoint = await process.start()
        connection = DeepseekConnection(
            DeepseekApiClient(
                base_url=endpoint,
                http_client=httpx2.AsyncClient(base_url=str(endpoint)),
            ),
            provider=provider,
        )
        try:
            await connection.__aenter__()
            if process.launch_token is not None:
                await connection.client.authenticate(process.launch_token)
            if not await connection.client.answering(
                discover_providers=name == "core"
                and self.providers.host_provider(self.agent_id) is not None
            ):
                raise RuntimeError(f"dsh reported {endpoint} but does not answer there")

            async def answer(
                frame: ApprovalRequestedFrame | QuestionRequestedFrame,
            ) -> RpcResult | None:
                if self.sessions.get(frame.session_id) is not connection:
                    return None
                return await self.handler(frame)

            await connection.start(
                answer_interaction=answer,
                commands=self.commands,
                agent_id=self.agent_id,
            )
        except BaseException:
            await connection.__aexit__()
            await process.stop()
            raise
        self.connections[name] = connection
        self.processes[name] = process
        if isinstance(habitat, ManagedHabitat):
            habitat.resources.push_async_callback(self.close, name)
        return connection
