"""The DeepSeek Harness (dsh) agent tentacle.

Driven runs go to an owned `dsh web` child over its `/api` gateway, with approvals
and questions bridged to a human; native sessions arrive through the hook and
stream routes mounted here, into `DeepseekHookIngest` and `DeepseekEventTailer`.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, ClassVar, overload
from uuid import uuid4

from anyio.abc import ObjectSendStream
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    WebSocket,
    WebSocketDisconnect,
    WebSocketException,
)
from fastapi.responses import JSONResponse
from octomate_protocol.deepseek import (
    ErrResult,
    InlineMedia,
    OkResult,
    RpcError,
    RpcResult,
)
from octomate_protocol.stream import (
    STREAM_PROTOCOL,
    StreamEof,
    StreamFinalize,
    StreamHello,
    StreamLine,
    StreamWelcome,
    client_message_adapter,
)
from pydantic import UUID7, ValidationError
from pydantic_ai import (
    AgentCapability,
    AgentModelSettings,
    AgentNativeTool,
    AgentRunResult,
    AgentRunResultEvent,
    UsageLimits,
)
from pydantic_ai.agent.abstract import (
    AgentInstructions,
    AgentMetadata,
    EventStreamHandler,
    RunOutputDataT,
)
from pydantic_ai.exceptions import AgentRunError
from pydantic_ai.messages import BinaryContent, TextContent, ToolCallPart, UserContent
from pydantic_ai.models import KnownModelName, Model
from pydantic_ai.output import OutputSpec
from pydantic_ai.tools import DeferredToolRequests, DeferredToolResults
from pydantic_ai.toolsets import AbstractToolset
from rich.style import Style
from uuid_utils.compat import uuid7
from yarl import URL

from octomate.config.agents import DeepseekConfig
from octomate.config.habitat import HabitatMode
from octomate.events import (
    ActionBatchAnsweredEvent,
    ActionBatchEvent,
    MessageSentEvent,
    RunReadyEvent,
)
from octomate.managers.habitat import Invocation
from octomate.mcp.base import OCTOMATE_MCP_PATH
from octomate.mcp.reh import RehMcpGateway
from octomate.mcp.server import octomate_instructions
from octomate.nerve import Impulse
from octomate.prompts import tagged
from octomate.providers import ProviderRegistry
from octomate.schemas.commands import (
    CommandCatalog,
    CommandContext,
    CommandDescriptor,
    CommandError,
    CommandIntent,
    CommandOutcome,
    CommandResult,
)
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.deferred import MAX_QUESTION_CHOICES, QuestionRequest
from octomate.schemas.habitat import HabitatScope
from octomate.schemas.model import ModelMeta
from octomate.schemas.segments import TextSegment
from octomate.schemas.user import UserProfile
from octomate.signals import DeferredActionBatchResponse
from octomate.telemetry import agent_input_message_attributes, deepseek_logfire
from octomate.tentacles.agent import AgentSpecInput, AgentTentacle
from octomate.tentacles.deferred import DeferredSuspender
from octomate.tentacles.hooks import hook_guard, hook_sender
from octomate.tentacles.locks import SessionLocks
from octomate.tentacles.stream import ReactEventStream, ReactStreamEvent
from octomate.types.json import JsonObject, JsonValue
from octomate.utils import complete_on_cancel
from tentacles.deepseek.adapter import (
    DEEPSEEK_PROVIDER_NAME,
    DeepseekRunAccumulator,
)
from tentacles.deepseek.catalog import FORK_COMMAND, DeepseekCommandDescriptor
from tentacles.deepseek.compactions import DeepseekCompactions
from tentacles.deepseek.hooks import DeepseekHookInput
from tentacles.deepseek.ingest import DeepseekHookIngest
from tentacles.deepseek.ink import DeepseekInk, TurnFrame
from tentacles.deepseek.schema import DeepseekMcpConnection
from tentacles.deepseek.tailer import DeepseekEventTailer
from tentacles.deepseek.wire import (
    ApprovalRequestedFrame,
    CommandExecutionValue,
    ModelCatalog,
    PermissionCatalog,
    PermissionPresetData,
    QuestionRequestedFrame,
    SessionAssistantFrame,
    SessionCreateValue,
    SessionProjectionsValue,
    SessionPromptValue,
    StreamErrorFrame,
    history_entry_adapter,
    text_of,
    user_message_of,
)

if TYPE_CHECKING:
    from octomate.base import Octomate
    from octomate.managers.auth import AuthManager
    from octomate.managers.conversation import ConversationManager
    from octomate.managers.deferred import DeferredActionManager
    from octomate.managers.user import UserManager
    from octomate.managers.workspaces import WorkspaceManager
    from octomate.mcp.base import KnownBearers

logger = logging.getLogger(__name__)


@dataclass
class DeepseekBridgeContext:
    """The driven turn a dsh approval or question is answered for.

    Held per session while the turn runs; `interactive` is whether a human exists to
    ask at all.
    """

    conversation: Conversation
    session_allowed: set[str]
    interactive: bool
    # What a request pauses the turn on, and the turn's own frames, where its
    # batch joins the stream.
    suspender: DeferredSuspender | None
    frames: asyncio.Queue[TurnFrame]


@dataclass
class DeepseekTentacle(AgentTentacle[str, None]):
    """WIP DeepSeek Harness (dsh) exposed as an Octomate agent tentacle.

    Owns a `dsh web` child with private extension configuration and shared
    native settings and session data. Existing runtimes are never attached. The
    tentacle drives the harness over the `/api` gateway — HTTP POSTs for unary
    calls, the Remote mux WebSocket for events, `POST /api/$events/result` for
    answering the approvals and questions dsh pushes mid-turn. dsh owns its
    conversation state through sessions: octomate stores the dsh session id as
    the conversation `external_id` and prompts the same session for later
    turns. The event
    stream is translated into the same pydantic-ai event and message
    projections channel feelers already render for other agents.

    Native sessions — ones a person drives in dsh's own web UI, CLI, or
    another gateway client — are ingested too: the hook router takes the
    events dsh's `dsh-hooks-claude-code` bridge POSTs in, and the stream
    endpoint takes each session's history entries from the client-side tail
    (`octomate deepseek tail`, reading *its* machine's dsh gateway) for the
    tailer to assemble into turns. Sessions this tentacle is driving are excluded
    from native ingest because their runs are already recorded here.
    """

    # TODO: Implement fork_session when DSH supports a destination cwd.
    # Until then, inherit the base rejection to keep teleport/fork blocked.

    type: ClassVar[str] = "deepseek"
    requires_publishing: ClassVar[bool] = True
    habitable: ClassVar[tuple[HabitatMode, ...]] = ("native", "workspace", "hosted")
    # dsh approvals/questions are answered in-process through mux frames while
    # the turn stays live. `pending` parks the card response futures.
    in_process: ClassVar[bool] = True
    # DeepSeek's own blue, so dsh's lines read as dsh's in a shared console.
    brand_color: ClassVar[Style | None] = Style(color="#4D6BFE", bold=True)
    default_icon_url: ClassVar[URL | None] = URL("/agent-icons/deepseek.svg")

    id: str = field(default=type, init=False)
    config: DeepseekConfig = field(init=False)  # ty: ignore[incompatible-mutable-override]
    default_provider: str | None = field(init=False)
    ink: DeepseekInk = field(init=False, repr=False)  # ty: ignore[incompatible-mutable-override]
    conversations: ConversationManager = field(init=False, repr=False)
    workspaces: WorkspaceManager = field(init=False, repr=False)
    deferred_actions: DeferredActionManager = field(init=False, repr=False)
    users: UserManager = field(init=False, repr=False)
    providers: ProviderRegistry = field(init=False, repr=False)
    bearers: KnownBearers = field(init=False, repr=False)
    bridge_contexts: dict[str, DeepseekBridgeContext] = field(
        default_factory=dict, init=False
    )

    description: str = "WIP DeepSeek Harness coding agent for repository-aware software engineering tasks."

    async def apply_permission_mode(
        self, conversation: Conversation, mode: str
    ) -> None:
        session_id = conversation.external_id
        if session_id is not None and session_id in self.driven_sessions:
            connection = await self.ink.acquire(session_id=session_id)
            await connection.set_permission_mode(session_id, mode)

    def __init__(
        self,
        octomate: Octomate,
        *,
        config: DeepseekConfig,
        auth: AuthManager | None,
        description: str | None = None,
    ) -> None:
        super().__init__(
            id=self.id,
            octomate=octomate,
            nerves=octomate.nerves,
            commands=octomate.commands,
            projects=octomate.projects,
            threads=octomate.threads,
            files=octomate.files,
            auth=auth,
            config=config,
        )
        self.conversations = octomate.conversations
        self.workspaces = octomate.workspaces
        self.deferred_actions = octomate.deferred_actions
        self.users = octomate.users
        self.providers = octomate.providers
        self.bearers = octomate.bearers
        self.description = description or self.description
        self.ink = DeepseekInk(tentacle=self, commands=self.commands)
        self.bridge_contexts = {}
        self.pendings = {}
        self.models = {}
        self.default_provider = None
        # Serializes turns per conversation: dsh queues a second prompt into a
        # live turn as steering, which would interleave two runs' frames.
        self.conversation_locks = SessionLocks()
        self.session_locks = SessionLocks()
        self.session_tailer = DeepseekEventTailer(
            self.conversations,
            self.threads,
            self.session_locks,
            agent_tentacle_id=self.id,
        )
        self.session_ingest = DeepseekHookIngest(
            self.octomate,
            self.session_tailer,
            self.session_locks,
        )

    @cached_property
    def hook_router(self) -> APIRouter:
        """The hook pipe native dsh sessions POST their events into, and the
        stream endpoint every session's client-side tail feeds history entries
        through (`octomate deepseek tail`) — a tail that reads its machine's
        dsh gateway, not a file, since the log is zstd-framed and the gateway
        serves it decoded. The server never speaks to a client machine's dsh.
        The guard covers the websocket too: FastAPI runs router dependencies
        at the handshake, so a bad bearer is denied with the same 401 before
        any socket opens."""
        verifier = hook_guard(self.bearers)
        resolve_sender = hook_sender(self.users, self.id, verifier)
        router = APIRouter(tags=[self.type], dependencies=[Depends(verifier)])

        @router.post("/hooks/deepseek", summary="dsh native-session hook pipe")
        async def receive_hook(
            event: DeepseekHookInput,
            # FastAPI resolves the authenticated profile for this request.
            sender: UserProfile = Depends(resolve_sender),  # noqa: B008
        ) -> JSONResponse:
            await self.authorize_native_session(event.session_id, sender, cwd=event.cwd)
            await self.session_ingest.handle(event)
            return JSONResponse({})

        @router.websocket("/hooks/deepseek/stream")
        async def stream(
            websocket: WebSocket,
            # `param: T = Depends(dep)` is FastAPI's own dependency contract;
            # ruff's B008 exemption misses it when T is a custom class (it is
            # fine with `str`), so the rule bends rather than the checked type.
            sender: UserProfile = Depends(resolve_sender),  # noqa: B008
        ) -> None:
            await self.stream_session(websocket, sender)

        return router

    async def stream_session(self, websocket: WebSocket, sender: UserProfile) -> None:
        """Validate the remote tail's protocol and attach it as an external session.

        `sender` is the verified bearer's profile, resolved at the handshake,
        whose ledger this stream writes.
        """
        await websocket.accept()
        try:
            hello = client_message_adapter.validate_json(await websocket.receive_text())
        except ValidationError:
            await websocket.close(code=1008, reason="expected a hello message")
            return
        except WebSocketDisconnect:
            return
        if not isinstance(hello, StreamHello):
            await websocket.close(code=1008, reason="expected a hello message")
            return
        if hello.protocol != STREAM_PROTOCOL:
            await websocket.close(
                code=1008,
                reason=f"protocol {hello.protocol} unsupported; server speaks "
                f"{STREAM_PROTOCOL}",
            )
            return
        address = ChannelAddress(
            channel_tentacle_id=self.id,
            chat_type="thread",
            chat_id=hello.session_id,
            user_id=sender.channel_user_id,
        )
        try:
            await self.authorize_native_session(hello.session_id, sender, cwd=hello.cwd)
        except HTTPException as error:
            await websocket.close(code=1008, reason=str(error.detail))
            return
        try:
            async with (
                self.driving(hello.session_id, native=True),
                self.nerve.publish(address) as impulses,
            ):
                await self.stream_attached(websocket, hello, sender, address, impulses)
        except WebSocketDisconnect:
            pass
        except Exception:
            logger.exception("session %s: transcript sync failed", hello.session_id)
            await websocket.close(code=1011, reason="transcript sync failed")

    async def stream_attached(
        self,
        websocket: WebSocket,
        hello: StreamHello,
        sender: UserProfile,
        address: ChannelAddress,
        impulses: ObjectSendStream[Impulse],
    ) -> None:
        """The attached half of a stream connection: register the session,
        answer the resume seq, then feed each framed entry through the
        tailer's assembly. Offsets are event seqs (`end` is `seq + 1`), and
        the contiguity check works unchanged in that space — dsh seqs are
        dense per session. dsh turns close on their own `turn/end` lines, so
        nothing commits at the boundary either way; a `Stop` on the hook pipe
        reaches here as the state's `stop_event` (`stop_turn`, once the
        stopped turn is durable or its wait ran out), and the relayed
        `finalize` asks the client for its final drain and `eof`."""
        state, offsets = await self.session_tailer.attach_remote(
            hello.session_id,
            Path(hello.transcript_path),
            hello.cwd,
            sender,
            address,
            impulses,
        )
        logger.info(
            "session %s: remote tail connected (octomate-cli %s)",
            hello.session_id,
            hello.client_version or "unversioned",
        )
        if state.conversation is None:
            raise RuntimeError("Attached DeepSeek session has no conversation")
        conversation_id = state.conversation.id
        await websocket.send_text(
            StreamWelcome(
                conversation_id=conversation_id,
                offsets=offsets,
                max_file_size=self.files.attachments.max_file_size,
                max_files_per_message=self.files.attachments.max_files_per_message,
            ).model_dump_json()
        )

        async def relay_finalize() -> None:
            await state.stop_event.wait()
            try:
                await websocket.send_text(StreamFinalize().model_dump_json())
            except Exception:
                logger.debug(
                    "session %s: finalize relay lost its socket", hello.session_id
                )

        async def events() -> AsyncGenerator[ReactStreamEvent[str], None]:
            expected = offsets[conversation_id]
            while True:
                try:
                    message = client_message_adapter.validate_json(
                        await websocket.receive_text()
                    )
                except WebSocketDisconnect:
                    return
                match message:
                    case StreamEof():
                        return
                    case StreamHello():
                        await websocket.close(
                            code=1008, reason="hello already received"
                        )
                        return
                    case StreamLine() if message.conversation_id != conversation_id:
                        await websocket.close(
                            code=1008, reason="deepseek streams a single sequence"
                        )
                        return
                    case StreamLine() if message.start != expected:
                        await websocket.close(
                            code=4000,
                            reason=f"seq gap: expected {expected}, got {message.start}",
                        )
                        return
                    case StreamLine():
                        expected = message.end
                    case _:
                        await websocket.close(
                            code=1008, reason="expected a transcript line"
                        )
                        return
                sizes = message.attachment_sizes
                try:
                    entry = history_entry_adapter.validate_json(message.line)
                except ValidationError:
                    if sizes:
                        raise
                    logger.debug("skipping unparseable dsh history entry")
                    continue
                count = len(sizes) + sum(
                    isinstance(ref, InlineMedia)
                    for ref in entry.event.prompt_attachments
                )
                over_limit = count > self.files.attachments.max_files_per_message
                files: dict[str, bytes] = {}
                for key, size in sizes.items():
                    data = await self.receive_attachment(
                        websocket, key, size, discard=over_limit
                    )
                    if data is not None:
                        files[key] = data
                async with contextlib.aclosing(
                    self.session_tailer.feed_remote(
                        state, entry, files=files, over_limit=over_limit
                    )
                ) as decoded:
                    async for event in decoded:
                        yield event

        relay = asyncio.create_task(relay_finalize())
        try:
            async with contextlib.aclosing(events()) as source:
                while not self.closing and (turn := await state.next_turn(source)):
                    await self.sense(state.awake_signal, source=turn)
        except WebSocketDisconnect:
            pass
        except WebSocketException as error:
            await websocket.close(code=error.code, reason=error.reason)
        except ValidationError:
            await websocket.close(code=1008, reason="unparseable stream message")
        finally:
            relay.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await relay
            self.session_tailer.detach_remote(state)
        with contextlib.suppress(Exception):
            await websocket.close()

    async def receive_attachment(
        self, websocket: WebSocket, key: str, size: int, *, discard: bool
    ) -> bytes | None:
        """Drain skipped files without buffering them so the next frame stays aligned."""
        discard = discard or size > self.files.attachments.max_file_size
        data = None if discard else bytearray()
        digest = hashlib.sha256()
        remaining = size
        while remaining:
            frame = await websocket.receive()
            if frame["type"] == "websocket.disconnect":
                raise WebSocketDisconnect(frame["code"])
            chunk = frame.get("bytes")
            if not chunk or len(chunk) > remaining:
                raise WebSocketException(
                    code=1008, reason="invalid DeepSeek attachment chunk"
                )
            remaining -= len(chunk)
            digest.update(chunk)
            if data is not None:
                data.extend(chunk)
        if f"sha256:{digest.hexdigest()}" != key:
            raise WebSocketException(
                code=1008, reason="DeepSeek attachment checksum mismatch"
            )
        return bytes(data) if data is not None else None

    async def probe_commands(self, context: CommandContext) -> CommandCatalog:
        """Read the live session's registry without creating a session or turn."""
        conversation = context.conversation
        if conversation is None or not conversation.external_id:
            return CommandCatalog(
                context=context,
                status="unavailable",
                message="DSH command discovery requires an existing native session.",
            )
        async with contextlib.AsyncExitStack() as resources:
            if context.preferences is None:
                try:
                    connection = await self.ink.acquire(
                        session_id=conversation.external_id
                    )
                except (AgentRunError, RuntimeError):
                    return CommandCatalog(
                        context=context,
                        status="unavailable",
                        message="The DSH Remote connection is not running.",
                    )
            else:
                selection = context.preferences["habitat"]
                manager = self.habitats[selection.name]
                scope = HabitatScope(
                    user_id=context.user_id, thread_id=conversation.thread_id
                )
                habitat = await resources.enter_async_context(
                    manager.connect_profile(scope, selection.mode)
                )
                if habitat is None or habitat.mounts["home"] is None:
                    return CommandCatalog(
                        context=context,
                        status="unavailable",
                        message="No DSH profile exists in the selected habitat.",
                    )
                connection = await self.ink.acquire(
                    habitat,
                    provider=self.providers.get(context.preferences.get("provider")),
                    home=habitat.mounts["home"],
                    env=habitat.environment,
                    conversation_id=conversation.id,
                )
            entries = await connection.list_commands(conversation.external_id)
        descriptors = {entry.id: entry for entry in entries}
        descriptors["fork"] = descriptors.get("fork", FORK_COMMAND).model_copy(
            update={
                "unavailable_reason": FORK_COMMAND.unavailable_reason,
                "unavailable_kind": "unsupported",
            }
        )
        return CommandCatalog(
            context=context,
            status="ready",
            descriptors={
                entry.model_copy(
                    update={
                        "accepts_attachments": False,
                        "unavailable_reason": "Download session logs in the DSH web UI."
                        if entry.definition_id == "@deepseek-ai/dsh-session-log-export"
                        else entry.unavailable_reason,
                        "unavailable_kind": "unsupported"
                        if entry.definition_id == "@deepseek-ai/dsh-session-log-export"
                        else entry.unavailable_kind,
                    }
                )
                for entry in descriptors.values()
            },
        )

    def needs_invocation(self, descriptor: CommandDescriptor) -> bool:
        return isinstance(descriptor, DeepseekCommandDescriptor)

    async def execute_command(
        self,
        context: CommandContext,
        intent: CommandIntent,
        *,
        invocation: Invocation | None,
        deferred_suspender: DeferredSuspender | None = None,
        capabilities: Sequence[AgentCapability[None]] | None = None,
    ) -> AsyncGenerator[CommandOutcome | ReactStreamEvent[str], None]:
        """Own direct feedback and any immediate native turn in one command."""
        conversation = context.conversation
        if conversation is None or not conversation.external_id:
            yield CommandError(
                status="unavailable",
                message="Start a DSH session before running commands.",
            )
            return
        if intent.attachments:
            yield CommandError(
                status="unsupported",
                message="DSH command attachments are not supported yet.",
            )
            return
        catalog = await self.discover_commands(context)
        descriptor = {entry.id: entry for entry in catalog.descriptors}.get(
            intent.command_id
        )
        if not isinstance(descriptor, DeepseekCommandDescriptor):
            yield CommandError(
                status="stale", message="This command changed; refresh commands."
            )
            return
        session_id = conversation.external_id
        line = f"/{descriptor.name}"
        if intent.arguments:
            line += f" {intent.arguments}"
        if invocation is None:
            raise ValueError("This command requires a prepared invocation")
        connection = await self.ink.acquire(
            invocation.habitat,
            provider=self.providers.get(invocation.preferences.get("provider")),
            home=invocation.home,
            env=invocation.environment,
            cwd=str(invocation.cwd),
            additional_dirs=tuple(map(str, invocation.additional_dirs)),
            conversation_id=conversation.id,
            session_id=session_id,
        )
        async with (
            self.conversation_locks.hold(str(conversation.id)),
            self.driving(session_id),
            contextlib.AsyncExitStack() as resources,
        ):
            conversation = await self.conversations.get(
                conversation.id, with_runs=False
            )
            if await self.conversations.latest_cwd(conversation.id) != Path(
                invocation.cwd
            ):
                raise ValueError(
                    "DeepSeek cannot resume a session in a different or unverified workspace"
                )
            model = context.model or invocation.preferences.get("model")
            effort = await self.resolve_effort(
                conversation, model=model, preferences=invocation.preferences
            )
            permission_mode = (
                conversation.permission_mode
                or invocation.preferences.get("permission_mode")
            )
            if model is not None:
                await connection.select_model(
                    session_id,
                    model,
                    default_provider=self.default_provider,
                    reasoning_effort=effort,
                )
            if permission_mode is not None:
                await connection.set_permission_mode(session_id, permission_mode)
            queue = await connection.subscribe(session_id)
            resources.push_async_callback(connection.unsubscribe, session_id)
            self.bridge_contexts[session_id] = DeepseekBridgeContext(
                conversation=conversation,
                session_allowed=set(conversation.allowed_tools),
                interactive=True,
                suspender=deferred_suspender,
                frames=queue,
            )
            resources.callback(self.bridge_contexts.pop, session_id, None)
            execution = await connection.execute_command(session_id, line)
            if execution is None:
                yield CommandError(
                    status="stale",
                    message="DSH no longer recognizes this command; refresh commands.",
                )
                return
            async with contextlib.aclosing(
                self.command_events(context, execution, queue)
            ) as events:
                async for event in events:
                    yield event

    async def command_events(
        self,
        context: CommandContext,
        execution: CommandExecutionValue,
        queue: asyncio.Queue[TurnFrame],
    ) -> AsyncGenerator[CommandOutcome | ReactStreamEvent[str], None]:
        """Fence direct results by command ID, and record only an actual native turn.

        Immediate producers such as plan open their turn before command/done.
        Waiting for that record also drains events buffered behind the HTTP reply.
        Goal continuations need a longer lifecycle and are excluded from discovery.
        """
        conversation = context.conversation
        assert conversation is not None
        accumulator = DeepseekRunAccumulator(
            conversation_id=conversation.id,
            context_window=await self.conversations.latest_context_window(
                conversation.id
            ),
        )
        assert conversation.external_id is not None
        compactions = DeepseekCompactions(
            self.conversations, conversation, conversation.external_id
        )
        entered = False
        settled = False
        run_id = str(uuid7())
        while not settled or (accumulator.turn_started and not accumulator.turn_ended):
            frame = await queue.get()
            if isinstance(frame, ActionBatchEvent | ActionBatchAnsweredEvent):
                yield frame
                continue
            if isinstance(frame, StreamErrorFrame):
                accumulator.turn_error = frame.error.message
                break
            if isinstance(frame, SessionAssistantFrame):
                events = accumulator.consume_assistant_stream(frame)
            else:
                await compactions.consume(frame.event)
                data = frame.event.data
                if (
                    isinstance(data, dict)
                    and data.get("commandId") == execution.command_id
                ):
                    entered = entered or frame.event.type == "command/run"
                    settled = settled or frame.event.type == "command/done"
                if not entered:
                    continue
                if frame.event.type == "permission/preset":
                    await self.conversations.set_permission_mode(
                        conversation,
                        PermissionPresetData.model_validate(frame.event.data).preset,
                    )
                if (
                    frame.event.type == "user/message"
                    and (message := user_message_of(frame.event)) is not None
                    and message.source.kind in {"user", "user-question-reply"}
                ):
                    accumulator.begin(text_of(message.content))
                if (
                    frame.event.type == "turn/start"
                    and execution.result.text is not None
                ):
                    yield MessageSentEvent(
                        segments=[TextSegment(data={"text": execution.result.text})]
                    )
                events = accumulator.consume(frame)
            for event in events:
                yield event
        if accumulator.turn_started:
            await self.conversations.record_agent_run(
                conversation,
                run_id=run_id,
                messages=accumulator.messages,
                name="command",
                model_name=accumulator.route.model
                if accumulator.route is not None
                else None,
                context_window=accumulator.context_window,
                context_used=accumulator.context_used,
                permission_mode=conversation.permission_mode or context.permission_mode,
                cwd=context.cwd,
                external_id=conversation.external_id,
                native_turn_id=(
                    f"{conversation.external_id}:{accumulator.turn_number}"
                    if accumulator.turn_number is not None
                    else None
                ),
            )
            await compactions.record_memberships()
            if accumulator.turn_error or execution.result.kind == "error":
                raise AgentRunError(
                    accumulator.turn_error
                    or execution.result.text
                    or "DSH command failed."
                )
            yield AgentRunResultEvent(
                accumulator.build_result(
                    run_id=run_id, conversation_id=str(conversation.id)
                )
            )
            return
        await compactions.record_memberships()
        if accumulator.turn_error or execution.result.kind == "error":
            yield CommandError(
                status="failed",
                message=accumulator.turn_error
                or execution.result.text
                or "DSH command failed.",
            )
            return
        yield CommandResult(
            segments=[TextSegment(data={"text": execution.result.text})]
            if execution.result.text is not None
            else []
        )

    async def discover_models(self) -> None:
        connection = await self.ink.acquire()
        catalog = ModelCatalog.model_validate(
            self.unwrap(
                await connection.client.remote("models/catalog", {}),
                "models/catalog",
            )
        )
        for failure in catalog.failures:
            logger.warning(
                "dsh provider %s model discovery failed: %s",
                failure.id,
                failure.message,
            )
        models: dict[str, Model | str] = {}
        model_meta: dict[str, ModelMeta] = {}
        for provider in catalog.groups:
            for model in provider.models:
                key = f"{provider.id}:{model.id}"
                efforts = (
                    tuple(effort.id for effort in model.reasoning.efforts)
                    if model.reasoning is not None
                    else ()
                )
                models[key] = key
                model_meta[key] = ModelMeta(
                    model.description or model.name,
                    efforts,
                )
        if not models:
            raise ValueError("DeepSeek Harness advertised no available models")
        self.set_model_catalog(
            models,
            model_meta,
            default=f"{catalog.default.provider}:{catalog.default.model}",
        )
        self.default_provider = catalog.default.provider
        if detected := self.providers.discovered.get(self.id):
            detected.name = catalog.default.provider
            detected.base_url = connection.client.provider_urls.get(detected.name)
            match detected.name:
                case "deepseek-official" | "deepseek-account":
                    detected.api_format = "anthropic-messages"
                    detected.auth_type = (
                        "api_key"
                        if detected.name == "deepseek-official"
                        else "subscription"
                    )
                case _:
                    detected.api_format = detected.auth_type = None

    async def discover_permissions(self) -> None:
        connection = await self.ink.acquire()
        catalog = PermissionCatalog.model_validate(
            self.unwrap(
                await connection.client.remote("permissionPresets/catalog", {}),
                "permissionPresets/catalog",
            )
        )
        self.set_permission_catalog(catalog.options, catalog.default_preset)

    async def __aenter__(self) -> DeepseekTentacle:
        await self.ink.__aenter__()
        try:
            await self.discover_models()
            await self.discover_permissions()
            self.commands.invalidate(agent_id=self.id)
            return await super().__aenter__()
        except BaseException:
            await self.ink.__aexit__()
            raise

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        async def shutdown() -> None:
            await asyncio.gather(*self.run_tasks)
            self.session_ingest.shutdown()
            await self.session_tailer.shutdown()
            await self.ink.__aexit__(exc_type, exc_value, traceback)
            for future in list(self.pendings.values()):
                future.cancel()
            self.pendings.clear()
            self.bridge_contexts.clear()

        try:
            await super().__aexit__(exc_type, exc_value, traceback)
        finally:
            self.commands.invalidate(agent_id=self.id)
            await complete_on_cancel(shutdown())

    async def answer_interaction(
        self, frame: ApprovalRequestedFrame | QuestionRequestedFrame
    ) -> RpcResult | None:
        context = self.bridge_contexts.get(frame.session_id)
        if context is None:
            return None
        try:
            if isinstance(frame, ApprovalRequestedFrame):
                return await self.answer_approval(context, frame)
            return await self.answer_questions(context, frame)
        except Exception as error:
            logger.exception(
                "session %s: answering a dsh %s failed",
                frame.session_id,
                frame.type,
            )
            return ErrResult(error=RpcError(code="cancelled", message=str(error)))

    async def answer_approval(
        self, context: DeepseekBridgeContext, frame: ApprovalRequestedFrame
    ) -> RpcResult:
        if not context.interactive:
            # A commissioned run has no human, and dsh's ask-vs-never lives
            # inside the preset rather than in a swappable posture, so the
            # non-interactive contract is declining at the bridge.
            return OkResult(value="rejected")
        if frame.tool_name in context.session_allowed:
            return OkResult(value="allowed-once")
        args: JsonObject = {}
        if frame.reason:
            args["reason"] = frame.reason
        requests = DeferredToolRequests(
            approvals=[
                ToolCallPart(
                    tool_name=frame.tool_name,
                    args=args,
                    tool_call_id=frame.call_id or frame.approval_id,
                    provider_name=DEEPSEEK_PROVIDER_NAME,
                )
            ]
        )
        batch, response = await self._await_human(context=context, requests=requests)
        action = next(iter(batch.approvals))
        approved = response is not None and bool(
            response.approvals.get(action.id, False)
        )
        if approved and response is not None and response.allow_session:
            context.session_allowed.add(frame.tool_name)
            await self.conversations.grant_session_tool(
                context.conversation,
                frame.tool_name,
            )
        if approved:
            return OkResult(value="allowed-once")
        if response is None:
            return ErrResult(
                error=RpcError(
                    code="cancelled",
                    message=f"The approval for {frame.tool_name} expired "
                    "without a response.",
                )
            )
        return OkResult(value="rejected")

    async def answer_questions(
        self, context: DeepseekBridgeContext, frame: QuestionRequestedFrame
    ) -> RpcResult:
        if not context.interactive:
            return ErrResult(
                error=RpcError(
                    code="cancelled",
                    message="This run is non-interactive; nobody can answer.",
                )
            )
        questions: list[QuestionRequest] = []
        for item in frame.questions:
            request = QuestionRequest(question=item.question)
            choices = [option.label for option in (item.options or [])][
                :MAX_QUESTION_CHOICES
            ]
            if choices:
                request["choices"] = choices
            if item.detail:
                request["hint"] = item.detail
            if item.multi_select:
                request["multi_select"] = True
            questions.append(request)
        requests = DeferredToolRequests(
            calls=[
                ToolCallPart(
                    tool_name="deepseek_user_input",
                    args={"questions": questions},
                    tool_call_id=str(uuid7()),
                    provider_name=DEEPSEEK_PROVIDER_NAME,
                )
            ]
        )
        batch, response = await self._await_human(context=context, requests=requests)
        if response is None:
            return ErrResult(
                error=RpcError(code="cancelled", message="The user did not answer.")
            )
        # Batch questions carry their position in the call's list, so sorting
        # them realigns each with the dsh item it was built from. An answer
        # matching an option label, and a multi-select question's picks, are echoed
        # pristine into `selected` — dsh matches answers by label — while anything
        # else is `custom` text, and no answer is an answered-but-empty item, which
        # dsh accepts as a skip.
        answers: list[JsonValue] = []
        for item, action in zip(frame.questions, sorted(batch.questions), strict=False):
            answer = response.answers.get(action.id)
            labels = {option.label for option in (item.options or [])}
            payload: JsonObject = {"id": item.id, "selected": []}
            if isinstance(answer, list):
                payload["selected"] = [*answer]
            elif answer and answer in labels:
                payload["selected"] = [answer]
            elif answer:
                payload["custom"] = answer
            answers.append(payload)
        return OkResult(value={"answers": answers})

    async def _await_human(
        self,
        *,
        context: DeepseekBridgeContext,
        requests: DeferredToolRequests,
    ) -> tuple[ActionBatchEvent, DeferredActionBatchResponse | None]:
        if context.suspender is None:
            raise RuntimeError("a dsh approval mid-turn needs a suspender to pause on")
        # Waiting before the cards go up, so a quick answer cannot miss it.
        batch_id: UUID7 = uuid7()
        future: asyncio.Future[DeferredActionBatchResponse] = (
            asyncio.get_running_loop().create_future()
        )
        self.pendings[batch_id] = future
        try:
            batch = await context.suspender.pause(requests, batch_id=batch_id)
            context.frames.put_nowait(batch)
            try:
                response = await asyncio.wait_for(
                    asyncio.shield(future), self.config.approval_timeout
                )
            except (TimeoutError, asyncio.CancelledError) as error:
                await complete_on_cancel(
                    self.deferred_actions.mark_batch(batch_id, "expired")
                )
                if isinstance(error, asyncio.CancelledError):
                    raise
                return batch, None
        finally:
            self.pendings.pop(batch_id, None)
        await self.deferred_actions.resolve_batch(response)
        context.frames.put_nowait(ActionBatchAnsweredEvent.of(response))
        return batch, response

    @staticmethod
    def unwrap(result: RpcResult, method: str) -> JsonValue:
        """The business value, or the business failure as the run's failure —
        exactly as dsh reported it. Carrier failures arrive here too, already
        folded into the error branch by the client."""
        if isinstance(result, ErrResult):
            raise AgentRunError(
                f"dsh {method} failed: {result.error.message} ({result.error.code})"
            )
        return result.value

    async def sync_session_name(
        self, conversation: Conversation, session_id: str
    ) -> None:
        try:
            connection = await self.ink.acquire(session_id=session_id)
            value = self.unwrap(
                await connection.client.remote(
                    "session/projections", {"request": {"sessionId": session_id}}
                ),
                "session/projections",
            )
            if value is None:
                return
            name = SessionProjectionsValue.model_validate(value).values.title
        except (AgentRunError, OSError, ValidationError):
            logger.warning(
                "dsh session name lookup failed for %s", session_id, exc_info=True
            )
            return
        if not name or not name.strip():
            return
        await self.conversations.set_name(conversation, name)
        if conversation.parent_conversation_id is not None:
            return
        thread = await self.threads.get(conversation.thread_id, with_messages=False)
        if thread is None:
            raise ValueError(f"unknown thread {conversation.thread_id}")
        await self.threads.rename(thread, name)

    async def _iter_events(
        self,
        user_prompt: str | Sequence[UserContent] | None,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        source_thread_message_ids: Sequence[UUID7] | None = None,
        run_name: str | None,
        output_type: OutputSpec[RunOutputDataT] | None = None,
        model: Model | KnownModelName | str | None = None,
        effort: str | None = None,
        interactive: bool = True,
        instructions: AgentInstructions[None] = None,
        capabilities: Sequence[AgentCapability[None]] | None = None,
        deferred_suspender: DeferredSuspender | None = None,
    ) -> AsyncGenerator[ReactStreamEvent[str], None]:
        deepseek_model = model.model_name if isinstance(model, Model) else model
        conversation = invocation.conversation
        self.check_conversation(conversation, thread_id=invocation.thread_id)
        mcp = None
        if self.config.gateway and invocation.habitat.mode == "hosted":
            mcp = DeepseekMcpConnection(
                url=await RehMcpGateway.endpoint(self.octomate, invocation),
                conversation_id=conversation.id,
            )
        elif (
            self.config.gateway
            and (key := await self.runtime_api_key(invocation.owner_id)) is not None
            and key.bearer is not None
        ):
            mcp = DeepseekMcpConnection(
                url=f"{invocation.habitat.core_url}{OCTOMATE_MCP_PATH}",
                conversation_id=conversation.id,
                bearer=key.bearer,
            )
        connection = await self.ink.acquire(
            invocation.habitat,
            provider=self.providers.get(invocation.preferences.get("provider")),
            home=invocation.home,
            env=invocation.environment,
            cwd=str(invocation.cwd),
            additional_dirs=tuple(map(str, invocation.additional_dirs)),
            conversation_id=conversation.id,
            session_id=conversation.external_id,
            mcp=mcp,
        )
        client = connection.client
        if output_type is not None:
            raise ValueError(
                "DeepseekTentacle does not support structured output: dsh's "
                "session/prompt has no output schema"
            )

        accumulator = DeepseekRunAccumulator(
            conversation_id=conversation.id,
            context_window=await self.conversations.latest_context_window(
                conversation.id
            ),
        )
        accumulator.begin(user_prompt)

        if isinstance(user_prompt, str):
            prompt_text = user_prompt
        elif user_prompt:
            prompt_text = "\n".join(
                part.content if isinstance(part, TextContent) else part
                for part in user_prompt
                if isinstance(part, str | TextContent)
            )
        else:
            prompt_text = ""
        images = (
            [part for part in user_prompt if isinstance(part, BinaryContent)]
            if user_prompt is not None and not isinstance(user_prompt, str)
            else []
        )
        if not prompt_text and not images:
            raise ValueError("DeepseekTentacle requires a non-empty prompt")
        # dsh has no instructions channel on session/prompt, so run-level
        # instructions (a spawner's framing, mostly) travel inside the prompt —
        # marked, because everything else in there is what somebody said.
        if mcp is not None and mcp.bearer is None:
            prompt_text = (
                f"{tagged('instructions', octomate_instructions())}\n\n{prompt_text}"
            )
        if invocation.project_context:
            prompt_text = f"{invocation.project_context}\n\n{prompt_text}"
        if invocation.habitat.environment_instruction:
            prompt_text = (
                f"{invocation.habitat.environment_instruction}\n\n{prompt_text}"
            )
        if isinstance(instructions, str) and instructions:
            prompt_text = f"{tagged('instructions', instructions)}\n\n{prompt_text}"

        run_cwd = str(invocation.cwd)

        with deepseek_logfire.span(
            "DeepseekTentacle {agent_id} {run_name} [{conversation_address}]",
            agent_id=self.id,
            run_name=run_name or self.id,
            conversation_address=str(conversation_address),
            **agent_input_message_attributes(user_prompt),
        ):
            async with (
                self.conversation_locks.hold(str(conversation.id)),
                contextlib.AsyncExitStack() as resources,
            ):
                conversation = await self.conversations.get(
                    conversation.id, with_runs=False
                )
                effort = await self.resolve_effort(
                    conversation,
                    model=deepseek_model,
                    effort=effort,
                    preferences=invocation.preferences,
                )
                permission_mode = (
                    conversation.permission_mode
                    or invocation.preferences.get("permission_mode")
                )
                session_id = conversation.external_id
                if session_id and await self.conversations.latest_cwd(
                    conversation.id
                ) != Path(invocation.cwd):
                    raise ValueError(
                        "DeepSeek cannot resume a session in a different or unverified workspace"
                    )
                if not session_id:
                    # DSH creates the directory locally before resolving it through the FS plugin.
                    create_payload: JsonObject = {
                        "cwd": str(invocation.host_profile or run_cwd)
                    }
                    if self.config.agent_preset is not None:
                        create_payload["agentPreset"] = self.config.agent_preset
                    created = SessionCreateValue.model_validate(
                        self.unwrap(
                            await client.remote(
                                "session/create", {"request": create_payload}
                            ),
                            "session/create",
                        )
                    )
                    session_id = created.session_id
                    await self.conversations.set_external_id(conversation, session_id)
                    await self.ink.acquire(
                        invocation.habitat,
                        provider=self.providers.get(
                            invocation.preferences.get("provider")
                        ),
                        home=invocation.home,
                        env=invocation.environment,
                        cwd=str(invocation.cwd),
                        additional_dirs=tuple(map(str, invocation.additional_dirs)),
                        conversation_id=conversation.id,
                        session_id=session_id,
                        mcp=mcp,
                    )
                async with self.driving(session_id):
                    if deepseek_model is not None:
                        await connection.select_model(
                            session_id,
                            deepseek_model,
                            default_provider=self.default_provider,
                            reasoning_effort=effort,
                        )
                    if permission_mode is not None:
                        await connection.set_permission_mode(
                            session_id, permission_mode
                        )

                    queue = await connection.subscribe(session_id)
                    self.bridge_contexts[session_id] = DeepseekBridgeContext(
                        conversation=conversation,
                        session_allowed=set(conversation.allowed_tools),
                        interactive=interactive,
                        suspender=deferred_suspender,
                        frames=queue,
                    )
                    compactions = DeepseekCompactions(
                        self.conversations, conversation, session_id
                    )
                    prompted = False
                    try:
                        SessionPromptValue.model_validate(
                            self.unwrap(
                                await client.remote(
                                    "session/prompt",
                                    {
                                        "request": {
                                            "sessionId": session_id,
                                            "requestId": str(uuid4()),
                                            "mode": "queue",
                                            "content": await self.ink.prepare_prompt(
                                                client,
                                                session_id,
                                                prompt_text,
                                                images,
                                            ),
                                        }
                                    },
                                ),
                                "session/prompt",
                            )
                        )
                        prompted = True

                        async def interrupt() -> None:
                            self.unwrap(
                                await client.remote(
                                    "session/cancel",
                                    {"request": {"sessionId": session_id}},
                                ),
                                "session/cancel",
                            )

                        await resources.enter_async_context(
                            invocation.interruption.handling(interrupt)
                        )
                        yield RunReadyEvent()
                        while not accumulator.turn_ended:
                            frame = await queue.get()
                            if isinstance(
                                frame, ActionBatchEvent | ActionBatchAnsweredEvent
                            ):
                                # A batch the turn paused on, or its answer, for whoever draws the run.
                                yield frame
                                continue
                            if isinstance(frame, StreamErrorFrame):
                                accumulator.turn_error = f"dsh event stream failed mid-turn: {frame.error.message}"
                                break
                            if isinstance(frame, SessionAssistantFrame):
                                for event in accumulator.consume_assistant_stream(
                                    frame
                                ):
                                    yield event
                                continue
                            await compactions.consume(frame.event)
                            if (
                                self.config.instrument
                                and frame.event.type != "assistant/chunk"
                                and (
                                    accumulator.turn_started
                                    or frame.event.type == "turn/start"
                                )
                            ):
                                deepseek_logfire.info(
                                    "deepseek.event {event_type}",
                                    event_type=frame.event.type,
                                    session_id=session_id,
                                    event=frame.event.model_dump(mode="json"),
                                )
                            for event in accumulator.consume(frame):
                                yield event
                    finally:
                        self.bridge_contexts.pop(session_id, None)
                        if prompted and not accumulator.turn_ended:
                            with contextlib.suppress(Exception):
                                await client.remote(
                                    "session/cancel",
                                    {"request": {"sessionId": session_id}},
                                )
                        with contextlib.suppress(Exception):
                            await connection.unsubscribe(session_id)

                run_id = str(uuid7())
                recorded_run = await self.conversations.record_agent_run(
                    conversation,
                    run_id=run_id,
                    messages=accumulator.messages,
                    name=run_name,
                    model_name=accumulator.route.model
                    if accumulator.route is not None
                    else deepseek_model,
                    context_window=accumulator.context_window,
                    context_used=accumulator.context_used,
                    permission_mode=permission_mode,
                    cwd=Path(run_cwd),
                    external_id=session_id,
                    parent_run_id=invocation.parent_run_id,
                    parent_tool_call_id=invocation.parent_tool_call_id,
                    native_turn_id=(
                        f"{session_id}:{accumulator.turn_number}"
                        if accumulator.turn_number is not None
                        else None
                    ),
                )
                await compactions.record_memberships()
                await self.sync_session_name(conversation, session_id)
        await self.threads.bind_prompt_sources(
            source_thread_message_ids,
            run_id=run_id,
            messages=recorded_run.messages if recorded_run is not None else None,
        )
        invocation.interruption.check()
        if accumulator.turn_error:
            raise AgentRunError(accumulator.turn_error)
        yield AgentRunResultEvent(
            accumulator.build_result(
                run_id=run_id,
                conversation_id=str(conversation.id),
            )
        )

    @overload
    async def run(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        source_thread_message_ids: Sequence[UUID7] | None = None,
        run_name: str | None = None,
        output_type: None = None,
        deferred_tool_results: DeferredToolResults | None = None,
        deferred_suspender: DeferredSuspender | None = None,
        model: Model | KnownModelName | str | None = None,
        effort: str | None = None,
        interactive: bool = True,
        instructions: AgentInstructions[None] = None,
        deps: None = None,
        model_settings: AgentModelSettings[None] | None = None,
        usage_limits: UsageLimits | None = None,
        metadata: AgentMetadata[None] | None = None,
        output_retries: int | None = None,
        infer_name: bool = True,
        toolsets: Sequence[AbstractToolset[None]] | None = None,
        builtin_tools: Sequence[AgentNativeTool[None]] | None = None,
        event_stream_handler: EventStreamHandler[None] | None = None,
        capabilities: Sequence[AgentCapability[None]] | None = None,
        spec: AgentSpecInput | None = None,
    ) -> AgentRunResult[str]: ...

    @overload
    async def run(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        source_thread_message_ids: Sequence[UUID7] | None = None,
        run_name: str | None = None,
        output_type: OutputSpec[RunOutputDataT],
        deferred_tool_results: DeferredToolResults | None = None,
        deferred_suspender: DeferredSuspender | None = None,
        model: Model | KnownModelName | str | None = None,
        effort: str | None = None,
        interactive: bool = True,
        instructions: AgentInstructions[None] = None,
        deps: None = None,
        model_settings: AgentModelSettings[None] | None = None,
        usage_limits: UsageLimits | None = None,
        metadata: AgentMetadata[None] | None = None,
        output_retries: int | None = None,
        infer_name: bool = True,
        toolsets: Sequence[AbstractToolset[None]] | None = None,
        builtin_tools: Sequence[AgentNativeTool[None]] | None = None,
        event_stream_handler: EventStreamHandler[None] | None = None,
        capabilities: Sequence[AgentCapability[None]] | None = None,
        spec: AgentSpecInput | None = None,
    ) -> AgentRunResult[RunOutputDataT]: ...

    async def run(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        source_thread_message_ids: Sequence[UUID7] | None = None,
        run_name: str | None = None,
        output_type: OutputSpec[RunOutputDataT] | None = None,
        deferred_tool_results: DeferredToolResults | None = None,
        deferred_suspender: DeferredSuspender | None = None,
        model: Model | KnownModelName | str | None = None,
        effort: str | None = None,
        interactive: bool = True,
        instructions: AgentInstructions[None] = None,
        deps: None = None,
        model_settings: AgentModelSettings[None] | None = None,
        usage_limits: UsageLimits | None = None,
        metadata: AgentMetadata[None] | None = None,
        output_retries: int | None = None,
        infer_name: bool = True,
        toolsets: Sequence[AbstractToolset[None]] | None = None,
        builtin_tools: Sequence[AgentNativeTool[None]] | None = None,
        event_stream_handler: EventStreamHandler[None] | None = None,
        capabilities: Sequence[AgentCapability[None]] | None = None,
        spec: AgentSpecInput | None = None,
    ) -> AgentRunResult[str | RunOutputDataT]:
        result: AgentRunResult[str] | None = None
        async for event in self.observe_run(
            self._iter_events(
                user_prompt,
                conversation_address=conversation_address,
                invocation=invocation,
                source_thread_message_ids=source_thread_message_ids,
                run_name=run_name,
                output_type=output_type,
                model=model,
                effort=effort,
                interactive=interactive,
                instructions=instructions,
                capabilities=capabilities,
                deferred_suspender=deferred_suspender,
            )
        ):
            if isinstance(event, AgentRunResultEvent):
                result = event.result
        if result is None:
            raise RuntimeError("dsh run completed without a result")
        # ty loses the stream's output type when narrowing with isinstance.
        return result  # ty: ignore[unsound-return]

    @overload
    def run_stream_events(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        source_thread_message_ids: Sequence[UUID7] | None = None,
        run_name: str | None = None,
        output_type: None = None,
        deferred_tool_results: DeferredToolResults | None = None,
        deferred_suspender: DeferredSuspender | None = None,
        model: Model | KnownModelName | str | None = None,
        effort: str | None = None,
        interactive: bool = True,
        instructions: AgentInstructions[None] = None,
        deps: None = None,
        model_settings: AgentModelSettings[None] | None = None,
        usage_limits: UsageLimits | None = None,
        metadata: AgentMetadata[None] | None = None,
        output_retries: int | None = None,
        infer_name: bool = True,
        toolsets: Sequence[AbstractToolset[None]] | None = None,
        builtin_tools: Sequence[AgentNativeTool[None]] | None = None,
        capabilities: Sequence[AgentCapability[None]] | None = None,
        spec: AgentSpecInput | None = None,
    ) -> ReactEventStream[str]: ...

    @overload
    def run_stream_events(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        source_thread_message_ids: Sequence[UUID7] | None = None,
        run_name: str | None = None,
        output_type: OutputSpec[RunOutputDataT],
        deferred_tool_results: DeferredToolResults | None = None,
        deferred_suspender: DeferredSuspender | None = None,
        model: Model | KnownModelName | str | None = None,
        effort: str | None = None,
        interactive: bool = True,
        instructions: AgentInstructions[None] = None,
        deps: None = None,
        model_settings: AgentModelSettings[None] | None = None,
        usage_limits: UsageLimits | None = None,
        metadata: AgentMetadata[None] | None = None,
        output_retries: int | None = None,
        infer_name: bool = True,
        toolsets: Sequence[AbstractToolset[None]] | None = None,
        builtin_tools: Sequence[AgentNativeTool[None]] | None = None,
        capabilities: Sequence[AgentCapability[None]] | None = None,
        spec: AgentSpecInput | None = None,
    ) -> ReactEventStream[RunOutputDataT]: ...

    def run_stream_events(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        source_thread_message_ids: Sequence[UUID7] | None = None,
        run_name: str | None = None,
        output_type: OutputSpec[RunOutputDataT] | None = None,
        deferred_tool_results: DeferredToolResults | None = None,
        deferred_suspender: DeferredSuspender | None = None,
        model: Model | KnownModelName | str | None = None,
        effort: str | None = None,
        interactive: bool = True,
        instructions: AgentInstructions[None] = None,
        deps: None = None,
        model_settings: AgentModelSettings[None] | None = None,
        usage_limits: UsageLimits | None = None,
        metadata: AgentMetadata[None] | None = None,
        output_retries: int | None = None,
        infer_name: bool = True,
        toolsets: Sequence[AbstractToolset[None]] | None = None,
        builtin_tools: Sequence[AgentNativeTool[None]] | None = None,
        capabilities: Sequence[AgentCapability[None]] | None = None,
        spec: AgentSpecInput | None = None,
    ) -> ReactEventStream[str | RunOutputDataT]:
        return ReactEventStream(
            self.observe_run(
                self._iter_events(
                    user_prompt,
                    conversation_address=conversation_address,
                    invocation=invocation,
                    source_thread_message_ids=source_thread_message_ids,
                    run_name=run_name,
                    output_type=output_type,
                    model=model,
                    effort=effort,
                    interactive=interactive,
                    instructions=instructions,
                    capabilities=capabilities,
                    deferred_suspender=deferred_suspender,
                )
            )
        )
