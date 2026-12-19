"""The Codex agent tentacle.

Driven runs share one Codex app-server client, with server requests bridged
to a human; native sessions arrive through the hook and stream routes mounted here,
into `CodexHookIngest` and `CodexTranscriptTailer`.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import uuid
from collections.abc import AsyncGenerator, Generator, Sequence
from contextvars import Context, copy_context
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import cached_property
from io import BytesIO
from itertools import chain
from pathlib import Path
from types import TracebackType
from typing import (
    TYPE_CHECKING,
    ClassVar,
    NotRequired,
    TypedDict,
    cast,
    overload,
)

import anyio
from anyio.abc import ObjectSendStream
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
    WebSocketException,
)
from fastapi.responses import JSONResponse
from httpx2 import URL
from octomate_protocol.stream import (
    STREAM_PROTOCOL,
    StreamEof,
    StreamHello,
    StreamLine,
    StreamOpenSubagent,
    StreamSnapshotCursor,
    StreamSubagentOpened,
    StreamWelcome,
    client_message_adapter,
)
from octomate_protocol.visualizations import VISUALIZATION_REFERENCE, HtmlReference
from openai_codex import (
    AsyncThread,
    AsyncTurnHandle,
    InputItem,
    SkillInput,
    TextInput,
)
from openai_codex.api import ApprovalMode, Sandbox
from openai_codex.errors import InvalidRequestError, MethodNotFoundError
from openai_codex.generated.v2_all import (
    AgentMessageThreadItem,
    BaseBranchReviewTarget,
    ContextCompactionThreadItem,
    GuardianApprovalReviewStatus,
    ItemCompletedNotification,
    ItemGuardianApprovalReviewCompletedNotification,
    McpToolCallThreadItem,
    Personality,
    ReasoningEffort,
    ReasoningSummary,
    ReasoningSummaryValue,
    ReviewTarget,
    ThreadItem,
    ThreadTokenUsageUpdatedNotification,
    TurnCompletedNotification,
    TurnStartedNotification,
    TurnStatus,
    UncommittedChangesReviewTarget,
)
from openai_codex.models import Notification
from pydantic import UUID7, TypeAdapter, ValidationError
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
from pydantic_ai.messages import TextContent, ToolCallPart, UserContent
from pydantic_ai.models import KnownModelName, Model
from pydantic_ai.output import OutputSpec
from pydantic_ai.tools import DeferredToolRequests, DeferredToolResults
from pydantic_ai.toolsets import AbstractToolset
from rich.style import Style
from starlette.datastructures import Headers
from uuid_utils.compat import uuid7

from octomate.config.agents import CodexConfig
from octomate.config.channels import TrunklineChannelConfig
from octomate.events import (
    ActionBatchAnsweredEvent,
    ActionBatchEvent,
    ArtifactAvailableEvent,
    RunReadyEvent,
)
from octomate.habitat import HostedHabitat
from octomate.managers.habitat import Invocation
from octomate.mcp.reh import RehMcpGateway
from octomate.mcp.server import OCTOMATE_MCP_PATH, octomate_instructions
from octomate.nerve import Impulse
from octomate.schemas.artifacts import (
    CapturedMcpAppSource,
    HtmlArtifact,
    McpAppArtifact,
)
from octomate.schemas.auth import RuntimeApiKey
from octomate.schemas.commands import (
    CommandCatalog,
    CommandContext,
    CommandDescriptor,
    CommandError,
    CommandIntent,
    CommandOutcome,
    CommandResult,
)
from octomate.schemas.conversation import (
    ChannelAddress,
    Conversation,
)
from octomate.schemas.deferred import MAX_QUESTION_CHOICES, QuestionRequest
from octomate.schemas.files import FileVariant, Jsonl
from octomate.schemas.mcp import McpAppInvocation, McpAppResultMeta, NativeAppCall
from octomate.schemas.messages import ModelRequest, ModelResponse
from octomate.schemas.model import ModelMeta
from octomate.schemas.runs import ExternalAgentRun
from octomate.schemas.segments import TextSegment
from octomate.schemas.thread import ThreadKey
from octomate.schemas.triage import TeleportDecision
from octomate.schemas.user import UserProfile
from octomate.signals import DeferredActionBatchResponse
from octomate.streaming.files import FileTransferError, FileTransferSlot
from octomate.telemetry import (
    agent_input_message_attributes,
    codex_logfire,
)
from octomate.tentacles.agent import AgentSpecInput, AgentTentacle
from octomate.tentacles.channel import ChannelTentacle
from octomate.tentacles.codex.adapter import (
    CODEX_METADATA_SOURCE,
    CODEX_PROVIDER_NAME,
    CodexRunAccumulator,
    json_object_adapter,
)
from octomate.tentacles.codex.catalog import APP_COMMANDS
from octomate.tentacles.codex.hooks import CodexHookInput
from octomate.tentacles.codex.ingest import CodexHookIngest
from octomate.tentacles.codex.ink import CodexInk
from octomate.tentacles.codex.schemas import CodexCommandDescriptor
from octomate.tentacles.codex.tailer import CodexTranscriptTailer, TailState
from octomate.tentacles.codex.transcript import SessionMetadata, rollout_line_adapter
from octomate.tentacles.deferred import DeferredSuspender, Interjections
from octomate.tentacles.hooks import hook_guard, hook_sender
from octomate.tentacles.locks import SessionLocks
from octomate.tentacles.stream import ReactEventStream, ReactStreamEvent
from octomate.types.compactions import CompactionTrigger
from octomate.types.json import JsonObject
from octomate.types.permissions import PermissionMode
from octomate.utils import complete_on_cancel

if TYPE_CHECKING:
    from octomate.base import Octomate
    from octomate.managers.auth import AuthManager
    from octomate.managers.commands import CommandManager
    from octomate.managers.conversation import ConversationManager
    from octomate.managers.deferred import DeferredActionManager
    from octomate.managers.files import FileManager
    from octomate.managers.gateway import GatewayManager, OctomateSession
    from octomate.managers.habitat import HabitatManager
    from octomate.managers.project import ProjectManager
    from octomate.managers.thread import ThreadManager
    from octomate.managers.user import UserManager
    from octomate.managers.workspaces import WorkspaceManager
    from octomate.mcp.base import KnownBearers

logger = logging.getLogger(__name__)


@dataclass
class CodexBridgeContext:
    """The driven turn a Codex server request is answered for.

    Held by native thread ID while a turn runs, so shared SDK requests reach
    the correct conversation and channel context.
    """

    conversation: Conversation
    session_allowed: set[str]
    # What a request pauses the turn on, and how its batch reaches the turn's stream.
    suspender: DeferredSuspender | None
    interjections: Interjections[Notification]
    # Captured per turn: SDK transport threads have no run context.
    task_context: Context = field(default_factory=copy_context)


# The pinned SDK generates notifications but omits this server-request shape.
class CodexInputOption(TypedDict):
    """One choice offered on a Codex user-input question."""

    label: str
    description: str


class CodexInputQuestion(TypedDict):
    """One question in a Codex user-input request, with its optional choices."""

    id: str
    header: str
    question: str
    options: NotRequired[list[CodexInputOption] | None]


class CodexInputRequest(TypedDict):
    """The params of Codex's `item/tool/requestUserInput` server request."""

    itemId: str
    questions: list[CodexInputQuestion]


codex_input_adapter = TypeAdapter(CodexInputRequest)


@dataclass
class CodexTentacle(AgentTentacle[str, None]):
    """OpenAI Codex SDK runner exposed as an Octomate agent tentacle.

    Codex owns its conversation state through SDK threads. Octomate stores the
    Codex thread id as the conversation `external_id`, then resumes that thread for
    later turns. One app-server process serves the tentacle's discovery requests
    and conversation threads. Conversations persist their native thread IDs;
    Codex reports whether each thread is loaded. Discovery does not create a
    conversation thread. The notification stream is translated into the same
    pydantic-ai event and message projections that channel feelers already render
    for other agents.
    A `teleport` cast through the Octomate MCP server
    interrupts the turn, which ends as the deferral the graph performs and resumes
    the agent from, and a resumed run opens from what the graph resolved it with.
    """

    type: ClassVar[str] = "codex"
    id: str = field(default=type, init=False)
    config: CodexConfig = field(init=False)  # ty: ignore[incompatible-mutable-override]
    provider: str = field(init=False)
    ink: CodexInk = field(init=False, repr=False)  # ty: ignore[incompatible-mutable-override]
    conversations: ConversationManager = field(init=False, repr=False)
    deferred_actions: DeferredActionManager = field(init=False, repr=False)
    workspaces: WorkspaceManager = field(init=False, repr=False)
    users: UserManager = field(init=False, repr=False)
    bearers: KnownBearers = field(init=False, repr=False)
    auth: AuthManager | None = field(init=False, repr=False)
    gateway_manager: GatewayManager = field(init=False, repr=False)
    live_turns: dict[UUID7, AsyncTurnHandle] = field(default_factory=dict, init=False)
    conversation_locks: SessionLocks = field(default_factory=SessionLocks, init=False)
    bridge_contexts: dict[str, CodexBridgeContext] = field(
        default_factory=dict, init=False
    )

    # Codex approvals/questions are answered in-process through SDK callbacks while
    # the turn stays live. `pending` parks the card response futures.
    in_process: ClassVar[bool] = True
    default_model: str | None = field(default=None, init=False)

    permission_modes: tuple[PermissionMode, ...] = (
        PermissionMode(
            value="user_review",
            name="Ask for approval",
            description="Ask before editing external files or accessing the internet.",
        ),
        PermissionMode(
            value="auto_review",
            name="Approve for me",
            description="Automatically review requests to go beyond the workspace sandbox.",
        ),
        PermissionMode(
            value="full_access",
            name="Full access",
            description="Unrestricted filesystem and internet access without approval prompts.",
        ),
    )

    @property
    def default_permission_mode(self) -> str | None:
        return self.config.permission_mode

    async def apply_permission_mode(
        self, conversation: Conversation, mode: str
    ) -> None:
        # A first run may have assigned its native ID since the caller loaded it.
        current = await self.conversations.get(conversation.id, with_runs=False)
        if current.external_id is None:
            return
        await self.ink.set_permission_mode(
            current.external_id,
            conversation_id=current.id,
            approval_mode=ApprovalMode.auto_review
            if mode == "auto_review"
            else ApprovalMode.deny_all
            if mode == "full_access"
            else None,
            sandbox=Sandbox.full_access
            if mode == "full_access"
            else Sandbox.workspace_write,
        )

    # OpenAI's own green, so Codex's lines read as Codex's in a console it shares
    # with every other tentacle.
    brand_color: ClassVar[Style | None] = Style(color="#10A37F", bold=True)
    default_icon_url: ClassVar[str | None] = "/agent-icons/openai.svg"

    description: str = (
        "Codex coding agent for repository-aware software engineering tasks."
    )

    def __init__(
        self,
        octomate: Octomate,
        *,
        config: CodexConfig,
        habitats: HabitatManager,
        commands: CommandManager,
        projects: ProjectManager,
        threads: ThreadManager,
        files: FileManager,
        conversations: ConversationManager,
        deferred_actions: DeferredActionManager,
        workspaces: WorkspaceManager,
        users: UserManager,
        bearers: KnownBearers,
        auth: AuthManager | None,
        gateway_manager: GatewayManager,
        description: str | None = None,
    ) -> None:
        super().__init__(
            id=self.id,
            octomate=octomate,
            nerves=octomate.nerves,
            commands=commands,
            projects=projects,
            threads=threads,
            files=files,
            auth=auth,
            habitats=habitats,
        )
        self.conversations = conversations
        self.deferred_actions = deferred_actions
        self.workspaces = workspaces
        self.users = users
        self.bearers = bearers
        self.gateway_manager = gateway_manager
        self.config = config
        self.description = description or self.description
        self.live_turns = {}
        self.conversation_locks = SessionLocks()
        self.bridge_contexts = {}
        self.pendings = {}
        self.gateway = config.gateway
        self.models = {}
        self.provider = "openai"
        self.session_locks = SessionLocks()
        self.session_tailer = CodexTranscriptTailer(
            self.conversations,
            self.threads,
            self.files,
            self.session_locks,
            agent_tentacle_id=self.id,
        )
        self.session_ingest = CodexHookIngest(
            self.session_tailer,
            self.session_locks,
            conversations=self.conversations,
            threads=self.threads,
        )
        deployment = self.octomate.config
        self.ink = CodexInk(
            config,
            agent_id=self.id,
            mcp_url=URL(
                scheme="http",
                host="127.0.0.1"
                if deployment.host.is_unspecified
                else str(deployment.host),
                port=deployment.port,
                path=OCTOMATE_MCP_PATH,
            ),
            handler=self.handle_sdk_request,
        )

    @cached_property
    def hook_router(self) -> APIRouter:
        """The hook pipe native Codex sessions POST their events into, and the stream
        endpoint every session's client-side tail feeds raw rollout lines through
        (`octomate codex tail`) — the server never reads a rollout from disk, this
        machine's sessions included. The guard covers the websocket too: FastAPI
        runs router dependencies at the handshake, so a bad bearer is denied with
        the same 401 before any socket opens. Both routes check the verified
        profile against the native session's owner before changing its state."""
        verifier = hook_guard(self.bearers)
        resolve_sender = hook_sender(self.users, self.id, verifier)
        router = APIRouter(tags=[self.type], dependencies=[Depends(verifier)])

        @router.post(
            "/hooks/codex",
            summary="Codex native-session hook pipe",
        )
        async def receive_hook(
            event: CodexHookInput,
            # FastAPI resolves the authenticated profile for this request.
            sender: UserProfile = Depends(resolve_sender),  # noqa: B008
        ) -> JSONResponse:
            await self.authorize_native_session(event.session_id, sender, cwd=event.cwd)
            await self.session_ingest.handle(event)
            return JSONResponse({})

        # FastAPI resolves this custom profile dependency at the handshake.
        @router.websocket("/hooks/codex/stream")
        async def stream(
            websocket: WebSocket,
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
        client = websocket.client
        local_client = client is not None and client.host in {"127.0.0.1", "::1"}
        try:
            await self.authorize_native_session(
                hello.session_id, sender, cwd=hello.cwd if local_client else ""
            )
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
        except WebSocketException as error:
            await websocket.close(code=error.code, reason=error.reason)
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
        """The attached half of a stream connection: register the session, answer
        resume offsets, then feed each framed line through the tailer's assembly.
        Codex turns close on their own `task_complete`/`turn_aborted` lines, so
        nothing commits at the boundary either way — `eof` and a drop alike just
        return the registry slot. The stored prefix rebuilds the tailer on the
        server; the client resumes after it and uploads only appended bytes.
        A `Stop` on the hook pipe reaches here as the state's `stop_event`
        (`stop_turn`, once the stopped turn is durable or its wait ran out); the
        relay sends `finalize`, whose drain re-reads the client's files to EOF —
        rescuing bytes a missed watch wake left behind — and the tail exits until
        the next prompt's launcher. Codex fires no session-end hook, so a session
        that just stops ends by the client's own idle drain."""
        state, offsets = await self.session_tailer.attach_remote(
            hello.session_id,
            Path(hello.transcript_path),
            sender,
            address,
            impulses,
        )
        logger.info(
            "session %s: remote tail connected (octomate-cli %s)",
            hello.session_id,
            hello.client_version or "unversioned",
        )
        state.catchup_end = hello.catchup_end

        async def events() -> AsyncGenerator[ReactStreamEvent[str], None]:
            async for key, message in lines:
                async with contextlib.aclosing(
                    self.session_tailer.feed_remote(
                        state,
                        key,
                        message.line,
                        message.start,
                        message.end,
                        visualizations=message.visualizations,
                    )
                ) as decoded:
                    async for event in decoded:
                        yield event

        try:
            async with (
                contextlib.aclosing(
                    self.upload_lines(websocket, hello, state, offsets)
                ) as lines,
                contextlib.aclosing(events()) as source,
            ):
                while not self.closing and (turn := await state.next_turn(source)):
                    await self.sense(state.awake_signal, source=turn)
        finally:
            self.session_tailer.detach_remote(state)
        with contextlib.suppress(Exception):
            await websocket.close()

    async def upload_lines(
        self,
        websocket: WebSocket,
        hello: StreamHello,
        state: TailState,
        offsets: dict[UUID7, int],
    ) -> AsyncGenerator[tuple[str | None, StreamLine], None]:
        """Read stored history and validated upload frames in transcript order."""
        sender = state.sender
        conversation = state.conversation
        if conversation is None:
            raise ValueError("an upload requires its conversation")
        replacement: bytes | None = None

        async def persist(upload: UploadFile, start: int) -> FileVariant:
            if sender.user_id is None:
                raise FileTransferError("Stored transcripts require an owner")
            if replacement is not None and start == 0:
                await upload.seek(0)
                if await upload.read(len(replacement)) != replacement:
                    raise FileTransferError(
                        "Uploaded rollout differs from its opening metadata"
                    )
            stored = await self.conversations.store_transcript(
                upload,
                start,
                conversation=conversation,
                files=self.files,
                owner_id=sender.user_id,
                replace=replacement is not None and start == 0,
            )
            conversation.transcript_file_id = stored.id
            return stored

        slot = FileTransferSlot(
            websocket=websocket,
            conversation_id=conversation.id,
            persist=persist if sender.user_id is not None else None,
            filename=Path(hello.transcript_path).name,
            content_type="application/jsonl",
            offset=offsets[conversation.id],
        )

        async def relay_finalize() -> None:
            await state.stop_event.wait()
            try:
                await slot.finalize()
            except Exception:
                # The socket died first; the drain this asked for cannot happen, and
                # the next connect re-streams what it would have shipped.
                logger.debug(
                    "session %s: finalize relay lost its socket", hello.session_id
                )

        relay: asyncio.Task[None] | None = None
        try:
            if conversation.transcript_file_id is not None:
                if sender.user_id is None:
                    raise FileTransferError("Stored transcripts require an owner")
                slot.prefix = await self.files.read(
                    conversation.transcript_file_id, owner_id=sender.user_id
                )
                if hello.first_line and SessionMetadata.branches_from(
                    hello.first_line, slot.prefix, hello.session_id
                ):
                    replacement = hello.first_line.encode() + b"\n"
                    slot.prefix = b""
            state.catchup_end = max(state.catchup_end, len(slot.prefix))
            for raw in slot.prefix.split(b"\n")[:-1]:
                end = slot.offset + len(raw) + 1
                yield (
                    None,
                    StreamLine(
                        conversation_id=conversation.id,
                        line=raw.decode("utf-8", errors="replace"),
                        start=slot.offset,
                        end=end,
                    ),
                )
                slot.offset = end
            slot.stored_offset = len(slot.prefix)
            offsets[conversation.id] = slot.offset
            await websocket.send_text(
                StreamWelcome(
                    conversation_id=conversation.id,
                    offsets=offsets,
                    transcript=StreamSnapshotCursor(
                        offset=len(slot.prefix),
                        sha256=hashlib.sha256(slot.prefix).hexdigest(),
                    )
                    if slot.persist is not None
                    else None,
                ).model_dump_json()
            )
            relay = asyncio.create_task(relay_finalize())
            # Each line must begin where the preceding line ended.
            expected_offsets = dict(offsets)
            subagents: dict[UUID7, str] = {}
            while True:
                message = await slot.receive()
                if isinstance(message, StreamEof):
                    return
                if isinstance(message, StreamHello):
                    raise WebSocketException(code=1008, reason="hello already received")
                if isinstance(message, StreamOpenSubagent):
                    tail = await self.session_tailer.remote_subagent(
                        state, message.name, message.first_line or ""
                    )
                    child = tail.conversation if tail else None
                    if child is not None:
                        subagents[child.id] = message.name
                        expected_offsets[child.id] = 0
                    await websocket.send_text(
                        StreamSubagentOpened(
                            conversation_id=child.id if child else None, offset=0
                        ).model_dump_json()
                    )
                    continue
                key = message.conversation_id
                if (
                    key == conversation.id
                    and replacement
                    and message.start == 0
                    and message.line != hello.first_line
                ):
                    raise FileTransferError("Rollout differs from its opening metadata")
                if key not in expected_offsets or (
                    message.visualizations and key != conversation.id
                ):
                    raise FileTransferError("Invalid transcript conversation")
                want = expected_offsets[key]
                if message.start != want:
                    raise WebSocketException(
                        code=4000,
                        reason=f"offset gap for {key}: expected {want}, "
                        f"got {message.start}",
                    )
                expected_offsets[key] = message.end
                yield None if key == conversation.id else subagents[key], message
        except WebSocketDisconnect:
            pass
        except (ValidationError, FileTransferError, FileNotFoundError) as error:
            raise WebSocketException(
                code=1008, reason="invalid stream message"
            ) from error
        finally:
            if relay is not None:
                relay.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await relay
            await slot.close()

    async def read_fork_transcript(
        self, source: Conversation, *, owner_id: UUID7
    ) -> tuple[bytes, ExternalAgentRun]:
        """Read uploaded history and select its latest fully uploaded terminal turn."""
        if source.agent_tentacle_id != self.id or source.subagent_id:
            raise ValueError("Only root native Codex sessions can be forked here")
        thread = await self.threads.get(source.thread_id, with_messages=False)
        if thread is None or thread.kind != "native_thread":
            raise ValueError("Transcript imports require a tailed thread")
        if source.transcript_file_id is None or source.external_id is None:
            raise ValueError("Native Codex history has not been uploaded")
        data = await self.files.read(source.transcript_file_id, owner_id=owner_id)
        runs = sorted(
            (
                run
                for run in source.runs
                if isinstance(run, ExternalAgentRun)
                and run.native_session_id == source.external_id
                and run.end_offset is not None
                and 0 < run.end_offset <= len(data)
            ),
            key=lambda run: run.end_offset or 0,
            reverse=True,
        )
        completed_run: ExternalAgentRun | None = None
        for run in runs:
            offset = run.end_offset
            if offset is None:
                raise ValueError("Completed Codex turn has no transcript offset")
            if data[offset - 1 : offset] != b"\n":
                raise ValueError("Turn offset must end at a transcript line boundary")
            start = data.rfind(b"\n", 0, offset - 1) + 1
            closing = rollout_line_adapter.validate_json(data[start:offset])
            if (
                closing.type == "event_msg"
                and closing.payload.get("type") in {"task_complete", "turn_aborted"}
                and closing.payload.get("turn_id") == run.id
            ):
                completed_run = run
                break
        if completed_run is None:
            raise ValueError("No completed Codex turn has been fully uploaded")
        if completed_run.permission_mode is None:
            raise ValueError(
                "The completed Codex turn has no supported permission preset"
            )
        # Uploads may stop inside the next record; Codex selects the turn boundary.
        data = data[: data.rfind(b"\n") + 1]
        self.ink.import_metadata(data, external_id=source.external_id)
        return data, completed_run

    async def fork_transcript(
        self,
        source: Conversation,
        target: Conversation,
        *,
        owner_id: UUID7,
        cwd: Path,
    ) -> Conversation:
        """Import an owner's completed native history and fork it into an empty target."""
        conversations = self.conversations
        async with conversations.lock(target.key):
            source = await conversations.get(source.id)
            target = await conversations.get(target.id, with_runs=False)
            if source.agent_tentacle_id != self.id:
                raise ValueError("Transcript imports require a native Codex source")
            if target.agent_tentacle_id != self.id or source.id == target.id:
                raise ValueError("Transcript imports require a separate Codex target")
            if (
                target.external_id
                or target.transcript_file_id
                or await conversations.has_history(target.id)
            ):
                raise ValueError("Transcript imports require an empty target")
            if source.transcript_file_id is None or source.external_id is None:
                raise ValueError("Native Codex history has not been uploaded")
            data, completed_run = await self.read_fork_transcript(
                source, owner_id=owner_id
            )
            if completed_run.end_offset is None:
                raise ValueError("Completed Codex turn has no transcript offset")
            thread = await self.threads.get(target.thread_id, with_messages=False)
            if thread is None:
                raise FileNotFoundError("No destination thread")
            async with (
                self.inhabit(
                    thread=thread, conversation=target, owner_id=owner_id
                ) as invocation,
                self.files.partial_copy(
                    source.transcript_file_id,
                    end=completed_run.end_offset,
                    owner_id=owner_id,
                    media_type="application/jsonl",
                ) as snapshot,
                self.ink.import_transcript(
                    data,
                    external_id=source.external_id,
                    owner_id=owner_id,
                    habitat=invocation.habitat,
                    home=invocation.home,
                    env=invocation.habitat.environment,
                ) as imported_id,
            ):
                external_id = await self.ink.fork_session(
                    imported_id,
                    cwd=invocation.cwd,
                    habitat=invocation.habitat,
                    home=invocation.home,
                    env=invocation.habitat.environment,
                    last_turn_id=completed_run.id,
                )
                await conversations.fork(
                    source,
                    target,
                    external_id=external_id,
                    transcript=Jsonl.model_validate(snapshot),
                    permission_mode=completed_run.permission_mode,
                )
            return await conversations.get(target.id)

    async def probe_commands(self, context: CommandContext) -> CommandCatalog:
        """List app actions and inspect skills without preparing a workspace or turn."""
        conversation = context.conversation
        catalog = CommandCatalog(
            context=context,
            status="ready",
            descriptors={
                descriptor.model_copy(
                    update={
                        "unavailable_reason": "Run this conversation in Codex before using this command."
                    }
                )
                if descriptor.name in {"plan", "mcp", "compact"}
                and (conversation is None or conversation.external_id is None)
                else descriptor
                for descriptor in APP_COMMANDS
            },
        )
        if context.cwd is None or not await anyio.Path(context.cwd).is_dir():
            catalog.limitations.append(
                "Skills are discoverable after a conversation workspace exists."
            )
            return catalog
        try:
            entry = await self.ink.skills(context.cwd)
        except MethodNotFoundError:
            catalog.limitations.append(
                "This Codex runtime does not support skill discovery."
            )
            return catalog
        catalog.descriptors.update(
            CodexCommandDescriptor(
                id=f"skill:{skill.path.root}",
                name=skill.name,
                description=skill.description,
                path=Path(skill.path.root),
                scope=skill.scope,
                plugin_id=skill.plugin_id,
            )
            for skill in entry.skills
            if skill.enabled
        )
        catalog.limitations.extend(
            f"{error.path}: {error.message}" for error in entry.errors
        )
        return catalog

    def needs_invocation(self, descriptor: CommandDescriptor) -> bool:
        return isinstance(descriptor, CodexCommandDescriptor) or descriptor.id in {
            "builtin:init",
            "builtin:approve",
            "builtin:review",
            "builtin:mcp",
            "builtin:plan",
            "builtin:compact",
        }

    async def execute_command(
        self,
        context: CommandContext,
        intent: CommandIntent,
        *,
        invocation: Invocation | None,
        deferred_suspender: DeferredSuspender | None = None,
        capabilities: Sequence[AgentCapability[None]] | None = None,
    ) -> AsyncGenerator[CommandOutcome | ReactStreamEvent[str], None]:
        """Dispatch controls directly and stream only commands that start a run."""
        conversation = context.conversation
        catalog = await self.discover_commands(context)
        descriptors = {descriptor.id: descriptor for descriptor in catalog.descriptors}
        descriptor = descriptors.get(intent.command_id)
        if descriptor is None:
            yield CommandError(
                status="stale",
                message="This command is no longer available; refresh commands.",
            )
            return
        if descriptor.id in {
            "builtin:status",
            "builtin:mcp",
            "builtin:plan",
            "builtin:reasoning",
            "builtin:compact",
            "builtin:fork",
        }:
            yield await self.command_control(context, intent, invocation=invocation)
            return
        if conversation is None:
            raise ValueError("an agent command run requires a conversation")
        review: ReviewTarget | None = None
        approval: ItemGuardianApprovalReviewCompletedNotification | None = None
        inputs: list[InputItem]
        if isinstance(descriptor, CodexCommandDescriptor):
            inputs = [SkillInput(name=descriptor.name, path=str(descriptor.path))]
            prompt = f"/{descriptor.name}"
            if intent.arguments:
                inputs.append(TextInput(intent.arguments))
                prompt += f" {intent.arguments}"
        elif descriptor.id == "builtin:init":
            if intent.arguments.strip():
                yield CommandError(
                    status="unsupported", message="/init takes no arguments."
                )
                return
            prompt = (
                "Inspect this workspace and create or update AGENTS.md with concise, "
                "accurate instructions for agents working in this project. Use the "
                "repository's actual build, test and style conventions. Preserve "
                "existing project instructions that remain applicable."
            )
            inputs = [TextInput(prompt)]
        elif descriptor.id == "builtin:approve":
            review_id = intent.arguments.strip()
            if any(char.isspace() for char in review_id):
                yield CommandError(
                    status="unsupported", message="Use /approve [review-id]."
                )
                return
            try:
                approval = await self.command_approval(conversation, review_id)
            except ValueError as error:
                yield CommandError(status="unavailable", message=str(error))
                return
            prompt = "Retry the action I just explicitly approved from the preceding automatic review."
            inputs = [TextInput(prompt)]
        elif descriptor.id == "builtin:review":
            branch = intent.arguments.strip()
            if branch and (
                branch.startswith("-") or any(char.isspace() for char in branch)
            ):
                yield CommandError(
                    status="unsupported", message="Use /review [branch]."
                )
                return
            review = ReviewTarget(
                BaseBranchReviewTarget(type="baseBranch", branch=branch)
                if branch
                else UncommittedChangesReviewTarget(type="uncommittedChanges")
            )
            prompt = f"/review {branch}" if branch else "/review"
            inputs = []
        else:
            yield CommandError(
                status="unavailable",
                message=descriptor.unavailable_reason
                or "This command is not supported.",
            )
            return
        selected_model = self.resolve_model(context.model)
        if invocation is None:
            raise ValueError("This command requires a prepared invocation")
        async with contextlib.aclosing(
            self.observe_run(
                self._iter_events(
                    prompt,
                    native_input=inputs,
                    review=review,
                    approval=approval,
                    conversation_address=context.address,
                    invocation=invocation,
                    run_name=descriptor.name,
                    model=self.models[selected_model]
                    if selected_model is not None
                    else None,
                    deferred_suspender=deferred_suspender,
                    capabilities=capabilities,
                )
            )
        ) as events:
            async for event in events:
                yield event

    async def command_control(
        self,
        context: CommandContext,
        intent: CommandIntent,
        *,
        invocation: Invocation | None,
    ) -> CommandOutcome:
        """Apply native controls or Octomate-owned effort without a model run."""
        argument = intent.arguments.strip()
        conversation = context.conversation
        if intent.command_id == "builtin:status":
            if argument:
                return CommandError(
                    status="unsupported", message="/status takes no arguments."
                )
            effort = (conversation.effort if conversation else None) or (
                self.config.effort.value if self.config.effort is not None else None
            )
            text = (
                f"Agent: {self.id}\nModel: {context.model or self.default_model or 'runtime default'}\n"
                f"Permissions: {context.permission_mode or self.default_permission_mode}\n"
                f"Effort: {effort or 'runtime default'}\n"
                f"Conversation: {conversation.id if conversation else 'not created'}\n"
                f"Workspace: {context.cwd or 'not created'}\n"
                f"{await self.token_usage_status(conversation)}\n"
                f"{await self.ink.account_status()}"
            )
            return CommandResult(segments=[TextSegment(data={"text": text})])
        if conversation is None:
            raise ValueError("this command requires a conversation")
        if intent.command_id == "builtin:fork":
            if argument:
                return CommandError(
                    status="unsupported", message="/fork takes no arguments."
                )
            if conversation.external_id is None:
                return CommandError(
                    status="unavailable",
                    message="Run this conversation before forking it.",
                )
            async with self.conversation_locks.hold(str(conversation.id)):
                profile = await self.users.profile(
                    context.address.channel_tentacle_id, context.address.user_id
                )
                channel = self.octomate.tentacles[context.address.channel_tentacle_id]
                if profile is None or profile.user_id != context.user_id:
                    raise ValueError("The source conversation is no longer available.")
                if not isinstance(channel, ChannelTentacle):
                    raise ValueError(
                        "Forking requires a channel that can open a thread."
                    )
                source_thread = await self.threads.get(
                    conversation.thread_id, with_messages=False
                )
                if source_thread is None:
                    raise FileNotFoundError("No conversation")
                parent = replace(context.address, channel_thread_id=None)
                if parent.chat_type == "thread" and not isinstance(
                    channel.config, TrunklineChannelConfig
                ):
                    parent = replace(parent, chat_type="group")
                destination = await channel.start_thread(
                    parent,
                    self.threads.fork_title(conversation, source_thread) or "Fork",
                )
                target = await self.fork(
                    conversation,
                    ThreadKey.model_validate(destination),
                    sender=profile,
                    model=context.model,
                )
            return CommandResult(
                segments=[
                    TextSegment(
                        data={
                            "text": f"Forked into a new thread ({target.id}). Select it to continue; this conversation is unchanged."
                        }
                    )
                ]
            )
        if intent.command_id == "builtin:reasoning":
            effort = argument or None
            if effort is not None:
                try:
                    self.check_effort(context.model, effort)
                except ValueError as error:
                    return CommandError(status="unsupported", message=str(error))
            await self.conversations.set_effort(conversation, effort)
            text = f"Reasoning effort: {effort or 'default'}."
            return CommandResult(segments=[TextSegment(data={"text": text})])
        thread_id = conversation.external_id
        if thread_id is None:
            return CommandError(
                status="unavailable",
                message="Run this conversation in Codex before using this command.",
            )
        if intent.command_id in {"builtin:compact", "builtin:mcp"} and argument:
            return CommandError(
                status="unsupported",
                message=f"/{intent.command_id.removeprefix('builtin:')} takes no arguments.",
            )
        if intent.command_id == "builtin:plan" and argument not in {
            "",
            "on",
            "off",
        }:
            return CommandError(status="unsupported", message="Use /plan [on|off].")
        selected = self.resolve_model(context.model or self.default_model)
        model = self.models[selected] if selected is not None else None
        permission_mode = conversation.permission_mode or self.config.permission_mode
        self.check_permission_mode(permission_mode)
        if invocation is None:
            raise ValueError("This command requires a prepared invocation")
        async with (
            self.conversation_locks.hold(str(conversation.id)),
            contextlib.AsyncExitStack() as resources,
        ):
            environment = await resources.enter_async_context(
                self.ink.workspace(
                    invocation,
                    Sandbox.full_access
                    if permission_mode == "full_access"
                    else Sandbox.workspace_write,
                )
            )
            gateway_url, api_key = await self.driven_mcp(invocation)
            codex_thread, _ = await self.ink.open_thread(
                habitat=invocation.habitat,
                home=invocation.home,
                env=invocation.habitat.environment,
                thread_id=thread_id,
                conversation_id=conversation.id,
                gateway_url=gateway_url,
                api_key_id=api_key.runtime_nonce if api_key is not None else None,
                mcp_bearer=api_key.bearer if api_key is not None else None,
                cwd=str(invocation.cwd),
                additional_dirs=list(map(str, invocation.writable_dirs)),
                approval_mode=ApprovalMode.auto_review
                if permission_mode == "auto_review"
                else ApprovalMode.deny_all
                if permission_mode == "full_access"
                else None,
                base_instructions=self.config.base_instructions,
                developer_instructions="\n\n".join(
                    part
                    for part in (
                        self.config.developer_instructions,
                        invocation.project_context,
                        invocation.habitat.environment_instruction,
                        octomate_instructions()
                        if self.gateway
                        and isinstance(invocation.habitat, HostedHabitat)
                        else None,
                    )
                    if part
                )
                or None,
                ephemeral=self.config.ephemeral,
                model=model.model_name if isinstance(model, Model) else model,
                model_provider=self.provider if model is not None else None,
                personality=Personality(self.config.personality)
                if self.config.personality is not None
                else None,
                sandbox=Sandbox.full_access
                if permission_mode == "full_access"
                else Sandbox.workspace_write,
                environment=environment,
            )
            thread_id = codex_thread.id
            await resources.enter_async_context(self.driving(thread_id))
            if not self.config.ephemeral:
                resources.push_async_callback(
                    self.ink.release_thread, thread_id, conversation.id
                )
            if conversation.external_id != thread_id:
                await self.conversations.set_external_id(conversation, thread_id)
                conversation = await self.conversations.get(
                    conversation.id, with_runs=False
                )
            if intent.command_id == "builtin:compact":
                turn = await self.ink.start_command(thread_id)
                completed = await turn.run()
                if completed.status != TurnStatus.completed:
                    return CommandError(
                        status="failed",
                        message=completed.error.message
                        if completed.error
                        else f"Codex compaction {completed.status.value}.",
                    )
                await self.capture_compactions(
                    conversation,
                    thread_id=thread_id,
                    turn_id=completed.id,
                    items=completed.items,
                    trigger="manual",
                    happened_at=datetime.fromtimestamp(completed.completed_at, UTC)
                    if completed.completed_at is not None
                    else None,
                )
                return CommandResult(
                    segments=[
                        TextSegment(data={"text": "Conversation context compacted."})
                    ]
                )
            if intent.command_id == "builtin:mcp":
                text = await self.ink.mcp_status(thread_id)
                return CommandResult(segments=[TextSegment(data={"text": text})])
            if model is None:
                return CommandError(
                    status="unavailable",
                    message="Select a model before changing planning mode.",
                )
            effort = await self.resolve_effort(conversation, model=selected)
            await self.ink.set_plan_mode(
                thread_id,
                enabled=argument != "off",
                model=model.model_name if isinstance(model, Model) else model,
                effort=ReasoningEffort(effort)
                if effort is not None
                else self.config.effort,
            )
        text = f"Planning mode {'disabled' if argument == 'off' else 'enabled'} for subsequent turns."
        return CommandResult(segments=[TextSegment(data={"text": text})])

    async def capture_compactions(
        self,
        conversation: Conversation,
        *,
        thread_id: str,
        turn_id: str,
        items: list[ThreadItem],
        trigger: CompactionTrigger,
        happened_at: datetime | None,
    ) -> None:
        """Record completed identities, then enrich them from their matching rollout."""
        for entry in items:
            item = entry.root
            if not isinstance(item, ContextCompactionThreadItem):
                continue
            if conversation.external_id != thread_id:
                raise ValueError("Compaction belongs to a different native session")
            await self.conversations.record_driven_compaction(
                conversation,
                native_session_id=thread_id,
                native_compaction_id=item.id,
                trigger=trigger,
                happened_at=happened_at,
            )
            messages = await self.ink.compaction_messages(thread_id, turn_id, item.id)
            if messages:
                await self.conversations.record_driven_compaction(
                    conversation,
                    native_session_id=thread_id,
                    native_compaction_id=item.id,
                    trigger=trigger,
                    happened_at=happened_at,
                    messages=messages,
                )
                await self.conversations.record_native_memberships(
                    conversation, thread_id
                )

    async def token_usage_status(self, conversation: Conversation | None) -> str:
        """Render the latest recorded native usage snapshot for this Codex session.

        Native totals count all requests, including tool loops. The last request
        and context capacity are separate from those cumulative totals. Copied
        events from another native session do not describe this session's usage.
        """
        if conversation is None or conversation.external_id is None:
            return "Token usage: not reported yet."
        messages = await self.conversations.history(conversation.id)
        events = (
            event
            for message in reversed(messages)
            if (metadata := message.metadata) is not None
            and metadata.get("source") == CODEX_METADATA_SOURCE
            and isinstance(recorded := metadata.get("events"), list)
            for event in reversed(recorded)
            if isinstance(event, dict)
            and event.get("method") == "thread/tokenUsage/updated"
        )
        for event in events:
            snapshot = ThreadTokenUsageUpdatedNotification.model_validate(
                event["payload"]
            )
            if snapshot.thread_id != conversation.external_id:
                continue
            usage = snapshot.token_usage
            total = usage.total
            context = (
                f"{usage.model_context_window:,} tokens"
                if usage.model_context_window is not None
                else "not reported"
            )
            return (
                f"Token usage: {total.total_tokens:,} total "
                f"({total.input_tokens:,} input, {total.output_tokens:,} output; "
                f"{total.cached_input_tokens:,} cached input, "
                f"{total.reasoning_output_tokens:,} reasoning output)\n"
                f"Last request: {usage.last.total_tokens:,} tokens\n"
                f"Context window: {context}"
            )
        return "Token usage: not reported yet."

    async def command_approval(
        self, conversation: Conversation, review_id: str
    ) -> ItemGuardianApprovalReviewCompletedNotification:
        """Select a recorded denial from the latest run, inside command validation.

        A later run invalidates prior denials. Copied history cannot authorize a
        fork's actions: both the native session and turn must match the saved run.
        Multiple denials require an explicit review ID.
        """
        conversation = await self.conversations.get(conversation.id)
        run = conversation.latest_run
        if run is None or run.native_session_id != conversation.external_id:
            raise ValueError(
                "No automatic-review denial is available from the latest run."
            )
        events = (
            event
            for message in run.messages
            if (metadata := message.metadata) is not None
            and metadata.get("source") == CODEX_METADATA_SOURCE
            and isinstance(recorded := metadata.get("events"), list)
            for event in recorded
            if isinstance(event, dict)
            and event.get("method") == "item/autoApprovalReview/completed"
        )
        denials: dict[str, ItemGuardianApprovalReviewCompletedNotification] = {}
        for event in events:
            review = ItemGuardianApprovalReviewCompletedNotification.model_validate(
                event["payload"]
            )
            if (
                review.thread_id == conversation.external_id
                and review.turn_id == run.native_turn_id
                and review.review.status == GuardianApprovalReviewStatus.denied
            ):
                denials[review.review_id] = review
        if review_id:
            if review_id not in denials:
                raise ValueError(
                    "That review is not a denial from this conversation's latest run."
                )
            return denials[review_id]
        if len(denials) == 1:
            return next(iter(denials.values()))
        if not denials:
            raise ValueError(
                "No automatic-review denial is available from the latest run."
            )
        raise ValueError(
            "Choose a denial with /approve <review-id>: " + ", ".join(denials)
        )

    async def driven_mcp(
        self, invocation: Invocation
    ) -> tuple[str | None, RuntimeApiKey | None]:
        if isinstance(invocation.habitat, HostedHabitat):
            if not self.gateway:
                return None, None
            return await RehMcpGateway.endpoint(self.octomate, invocation), None
        return None, await self.runtime_api_key(invocation.owner_id)

    async def runtime_api_key(self, user_id: uuid.UUID | None) -> RuntimeApiKey | None:
        """Issue credentials only while the native runtime is available."""
        if user_id is not None and self.auth is not None and not self.ink.running:
            raise RuntimeError("Codex runtime is not running")
        return await super().runtime_api_key(user_id)

    async def discover_models(self) -> None:
        catalog = await self.ink.models()
        models: dict[str, Model | str] = {}
        model_meta: dict[str, ModelMeta] = {}
        for model in catalog.models:
            key = f"{catalog.provider}:{model.model}"
            efforts = tuple(
                option.reasoning_effort.value
                for option in model.supported_reasoning_efforts
            )
            default = (
                self.config.effort
                or catalog.configured_effort
                or model.default_reasoning_effort
            ).value
            models[key] = model.model
            model_meta[key] = ModelMeta(
                model.description or model.display_name,
                efforts,
                next((effort for effort in efforts if effort == default), None),
            )
        self.set_model_catalog(models, model_meta)
        self.default_model = (
            f"{catalog.provider}:{catalog.default_model}"
            if catalog.default_model is not None
            else None
        )
        self.provider = catalog.provider

    async def __aenter__(self) -> CodexTentacle:
        await self.ink.start(
            invalidate_commands=lambda agent_id: self.commands.invalidate(
                agent_id=agent_id
            )
        )
        try:
            await self.discover_models()
            return await super().__aenter__()
        except BaseException:
            with anyio.CancelScope(shield=True):
                await self.__aexit__()
            raise

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        async def shutdown() -> None:
            await asyncio.gather(*self.run_tasks)
            await self.session_tailer.shutdown()
            await self.ink.close()
            self.bridge_contexts.clear()
            for future in list(self.pendings.values()):
                future.cancel()
            self.pendings.clear()

        try:
            await super().__aexit__(exc_type, exc_value, traceback)
        finally:
            await complete_on_cancel(shutdown())

    async def _await_human(
        self,
        *,
        context: CodexBridgeContext,
        requests: DeferredToolRequests,
    ) -> tuple[ActionBatchEvent, DeferredActionBatchResponse | None]:
        if context.suspender is None:
            raise RuntimeError(
                "a Codex approval mid-turn needs a suspender to pause on"
            )
        # Waiting before the cards go up, so a quick answer cannot miss it.
        batch_id: UUID7 = uuid7()
        future: asyncio.Future[DeferredActionBatchResponse] = (
            asyncio.get_running_loop().create_future()
        )
        self.pendings[batch_id] = future
        try:
            batch = await context.suspender.pause(requests, batch_id=batch_id)
            context.interjections.interject(batch)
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
        context.interjections.interject(ActionBatchAnsweredEvent.of(response))
        return batch, response

    async def handle_sdk_request(
        self, method: str, params: JsonObject | None
    ) -> JsonObject:
        thread_id = (params or {}).get("threadId")
        context = (
            self.bridge_contexts.get(thread_id) if isinstance(thread_id, str) else None
        )
        if context is None:
            if method == "item/tool/requestUserInput":
                return {"answers": {}}
            return self.deny_sdk_request(f"Octomate has no live context for {method}.")
        if method == "item/tool/requestUserInput":
            answer = self.answer_sdk_user_input_request(context=context, params=params)
        elif self.is_mcp_tool_approval(method, params):
            answer = self.answer_sdk_mcp_tool_approval(
                context=context, params=params or {}
            )
        elif self.is_approval_request(method):
            answer = self.answer_sdk_approval_request(
                context=context, method=method, params=params
            )
        elif self.is_question_request(method):
            answer = self.answer_sdk_question_request(
                context=context, method=method, params=params
            )
        else:
            logger.warning("Unhandled Codex server request: %s", method)
            return {}
        return await asyncio.create_task(answer, context=context.task_context.copy())

    async def present_async_questions(
        self, item: AgentMessageThreadItem, *, suspender: DeferredSuspender | None
    ) -> ActionBatchEvent:
        """Async question items have no RPC to answer; replies continue the thread."""
        if suspender is None:
            raise RuntimeError("a Codex async question needs a suspender to present it")
        questions = [
            QuestionRequest(
                question=question.title,
                choices=(question.options or [])[:MAX_QUESTION_CHOICES] or None,
            )
            for question in item.questions or []
        ]
        return await suspender.request(
            DeferredToolRequests(
                calls=[
                    ToolCallPart(
                        tool_name="codex_async_user_input",
                        tool_call_id=item.id,
                        args={"questions": questions},
                        provider_name=CODEX_PROVIDER_NAME,
                    )
                ],
                metadata={item.id: {"kind": "codex_async_user_input"}},
            )
        )

    async def answer_sdk_user_input_request(
        self,
        *,
        context: CodexBridgeContext,
        params: JsonObject | None,
    ) -> JsonObject:
        """Present Codex's choices, including MCP consent, without choosing for
        the human. The reply must name Codex's question ids, not our card ids."""
        request = codex_input_adapter.validate_python(params)
        questions: list[QuestionRequest] = []
        for question in request["questions"]:
            options = (question.get("options") or [])[:MAX_QUESTION_CHOICES]
            questions.append(
                QuestionRequest(
                    question=question["question"],
                    choices=[option["label"] for option in options] or None,
                    hint="\n".join(
                        [
                            question["header"],
                            *(
                                f"{option['label']}: {option['description']}"
                                for option in options
                            ),
                        ]
                    ),
                )
            )
        batch, response = await self._await_human(
            context=context,
            requests=DeferredToolRequests(
                calls=[
                    ToolCallPart(
                        tool_name="codex_user_input",
                        tool_call_id=request["itemId"],
                        args={"questions": questions},
                        provider_name=CODEX_PROVIDER_NAME,
                    )
                ]
            ),
        )
        answers: JsonObject = {}
        if response is not None:
            for action in batch.questions:
                answer = response.answers.get(action.id)
                if answer:
                    question_id = request["questions"][action.position]["id"]
                    answers[question_id] = {
                        "answers": [answer] if isinstance(answer, str) else [*answer]
                    }
        return {"answers": answers}

    async def answer_sdk_approval_request(
        self,
        *,
        context: CodexBridgeContext,
        method: str,
        params: JsonObject | None,
    ) -> JsonObject:
        args = params or {}
        tool_name = self.approval_tool_name(method)
        if self.approval_is_allowed(context, tool_name):
            return {"decision": "accept"}
        tool_call_id = self.sdk_request_id(method, args)
        requests = DeferredToolRequests(
            approvals=[
                ToolCallPart(
                    tool_name=tool_name,
                    args=args,
                    tool_call_id=tool_call_id,
                    provider_name=CODEX_PROVIDER_NAME,
                )
            ]
        )
        batch, response = await self._await_human(
            context=context,
            requests=requests,
        )
        action = next(iter(batch.approvals))
        approved = response is not None and bool(
            response.approvals.get(action.id, False)
        )
        if approved and response is not None and response.allow_session:
            context.session_allowed.add(tool_name)
            await self.conversations.grant_session_tool(
                context.conversation,
                tool_name,
            )
        if approved:
            return {"decision": "accept"}
        if response is None:
            return self.deny_sdk_request(
                f"The approval for {tool_name} expired without a response."
            )
        return self.deny_sdk_request(
            f"The user declined permission to run {tool_name}."
        )

    async def answer_sdk_mcp_tool_approval(
        self, *, context: CodexBridgeContext, params: JsonObject
    ) -> JsonObject:
        """Codex asking to run an MCP tool, as an approve-or-decline card in Codex's
        own words, which are the only place it names the tool, showing the
        arguments the call would run with."""
        server = str(params.get("serverName") or "mcp")
        tool_call_id = self.sdk_request_id("mcpServer/elicitation/request", params)
        message = params.get("message")
        meta = params.get("_meta")
        arguments = meta.get("tool_params") if isinstance(meta, dict) else None
        requests = DeferredToolRequests(
            approvals=[
                ToolCallPart(
                    tool_name=f"codex_mcp_{server}",
                    args=arguments if isinstance(arguments, dict) else {},
                    tool_call_id=tool_call_id,
                    provider_name=CODEX_PROVIDER_NAME,
                )
            ],
            metadata={tool_call_id: {"description": message}}
            if isinstance(message, str)
            else {},
        )
        batch, response = await self._await_human(context=context, requests=requests)
        action = next(iter(batch.approvals))
        if response is not None and response.approvals.get(action.id, False):
            return {"action": "accept", "content": {}}
        return {"action": "decline"}

    async def answer_sdk_question_request(
        self,
        *,
        context: CodexBridgeContext,
        method: str,
        params: JsonObject | None,
    ) -> JsonObject:
        args = params or {}
        tool_call_id = self.sdk_request_id(method, args)
        question = self.question_from_sdk_request(method, args)
        requests = DeferredToolRequests(
            calls=[
                ToolCallPart(
                    tool_name="codex_user_input",
                    args={"questions": [question]},
                    tool_call_id=tool_call_id,
                    provider_name=CODEX_PROVIDER_NAME,
                )
            ]
        )
        batch, response = await self._await_human(
            context=context,
            requests=requests,
        )
        if response is None:
            return {"action": "decline", "message": "The user did not answer."}
        answers = [
            response.answers.get(action.id)
            for action in sorted(batch.questions)
            if response.answers.get(action.id)
        ]
        answer = "\n".join(
            item if isinstance(item, str) else ", ".join(item)
            for item in answers
            if item
        )
        if not answer:
            return {"action": "decline", "message": "The user did not answer."}
        content_key = self.question_content_key(args)
        return {"action": "accept", "content": {content_key: answer}, "answer": answer}

    @staticmethod
    def sdk_request_id(method: str, params: JsonObject) -> str:
        for key in ("itemId", "requestId", "id", "callId"):
            value = params.get(key)
            if isinstance(value, str):
                return value
        return method

    @staticmethod
    def deny_sdk_request(message: str) -> JsonObject:
        return {"decision": "deny", "message": message}

    @staticmethod
    def is_approval_request(method: str) -> bool:
        return method.endswith("/requestApproval") or "requestApproval" in method

    @staticmethod
    def approval_tool_name(method: str) -> str:
        if method == "item/commandExecution/requestApproval":
            return "codex_command_execution"
        if method == "item/fileChange/requestApproval":
            return "codex_file_change"
        stem = method.removesuffix("/requestApproval")
        sanitized = "".join(
            character if character.isalnum() else "_" for character in stem
        ).strip("_")
        return f"codex_{sanitized or 'approval'}"

    @staticmethod
    def approval_is_allowed(context: CodexBridgeContext, tool_name: str) -> bool:
        # Only "allow for session" grants are left to check here. A posture that
        # forgoes review says so to the SDK — `auto_review` reviews there, and the
        # sandbox bounds the rest — so no request reaches this bridge to short-circuit.
        return tool_name in context.session_allowed

    @staticmethod
    def is_mcp_tool_approval(method: str, params: JsonObject | None) -> bool:
        """Codex's approval prompt for an MCP tool call, which it sends as an
        elicitation marked with the kind of approval it is."""
        if method != "mcpServer/elicitation/request" or params is None:
            return False
        meta = params.get("_meta")
        return (
            isinstance(meta, dict)
            and meta.get("codex_approval_kind") == "mcp_tool_call"
        )

    @staticmethod
    def is_question_request(method: str) -> bool:
        lowered = method.lower()
        return "elicitation" in lowered or "question" in lowered

    @staticmethod
    def question_from_sdk_request(method: str, params: JsonObject) -> QuestionRequest:
        question = (
            params.get("message") or params.get("question") or params.get("prompt")
        )
        if not isinstance(question, str) or not question.strip():
            question = f"Codex is requesting input for {method}."
        return QuestionRequest(question=question)

    @staticmethod
    def question_content_key(params: JsonObject) -> str:
        schema = params.get("requestedSchema")
        if not isinstance(schema, dict):
            return "answer"
        properties = schema.get("properties")
        if not isinstance(properties, dict) or len(properties) != 1:
            return "answer"
        key = next(iter(properties))
        return key if isinstance(key, str) and key else "answer"

    @contextlib.contextmanager
    def track_turn(
        self, invocation_id: UUID7, turn: AsyncTurnHandle
    ) -> Generator[None]:
        self.live_turns[invocation_id] = turn
        try:
            yield
        finally:
            del self.live_turns[invocation_id]

    async def steer(
        self, invocation: Invocation, prompt: str | list[UserContent]
    ) -> None:
        turn = self.live_turns.get(invocation.id)
        if turn is None:
            raise RuntimeError(f"Invocation {invocation.id} has no active Codex turn")
        await turn.steer(
            prompt if isinstance(prompt, str) else self.ink.prepare_prompt(prompt)
        )

    async def sync_session_name(
        self,
        conversation: Conversation,
        codex_thread: AsyncThread,
        naming_task: asyncio.Task[str] | None,
    ) -> None:
        suggested = None
        if naming_task is not None:
            try:
                suggested = await asyncio.wait_for(naming_task, timeout=5)
            except Exception:
                logger.warning(
                    "Codex session naming failed for %s", codex_thread.id, exc_info=True
                )
        async with asyncio.timeout(5):
            name = await self.ink.sync_thread_name(codex_thread, suggested)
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
        source_thread_address: ChannelAddress | None = None,
        source_thread_message_ids: Sequence[UUID7] | None = None,
        run_name: str | None,
        output_type: OutputSpec[RunOutputDataT] | None = None,
        model: Model | KnownModelName | str | None = None,
        effort: str | None = None,
        interactive: bool = True,
        instructions: AgentInstructions[None] = None,
        capabilities: Sequence[AgentCapability[None]] | None = None,
        deferred_tool_results: DeferredToolResults | None = None,
        deferred_suspender: DeferredSuspender | None = None,
        native_input: list[InputItem] | None = None,
        review: ReviewTarget | None = None,
        approval: ItemGuardianApprovalReviewCompletedNotification | None = None,
    ) -> AsyncGenerator[ReactStreamEvent[str], None]:
        sdk_model = model.model_name if isinstance(model, Model) else model
        conversation = invocation.conversation
        self.check_conversation(conversation, thread_id=invocation.thread_id)
        if not self.ink.running:
            raise RuntimeError("CodexTentacle.run requires the tentacle to be entered")
        if output_type is DeferredToolRequests or (
            isinstance(output_type, (list, tuple))
            and DeferredToolRequests in output_type
        ):
            raise ValueError(
                "CodexTentacle does not support DeferredToolRequests in output_type"
            )

        if deferred_tool_results is not None:
            # A resumed run. The app-server takes no tool result back, so the graph's
            # resolution of the deferral is this turn's prompt, ledgered as one.
            user_prompt = self.resumed_prompt(deferred_tool_results)
            async_requests = [
                call_id
                for call_id in deferred_tool_results.calls
                if deferred_tool_results.metadata.get(call_id, {}).get("kind")
                == "codex_async_user_input"
            ]
            if async_requests:
                user_prompt = (
                    f"Answers to request_user_input_async {', '.join(async_requests)} "
                    f"(in question order):\n{user_prompt}"
                )
        accumulator = CodexRunAccumulator(conversation_id=conversation.id)
        artifact_messages: dict[str, list[UUID7]] = {}
        accumulator.begin(user_prompt)

        if output_type is not None:
            output_adapter: TypeAdapter[RunOutputDataT] | None = TypeAdapter(
                output_type
            )
            output_schema = json_object_adapter.validate_python(
                output_adapter.json_schema()
            )
        else:
            output_adapter = None
            output_schema: JsonObject | None = None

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
        if native_input is None and user_prompt and not isinstance(user_prompt, str):
            native_input = self.ink.prepare_prompt(user_prompt)
        if not prompt_text and not native_input:
            raise ValueError("CodexTentacle requires a non-empty prompt")
        # Run-level instructions are real instructions, not prompt text: they
        # join the thread's developer instructions (an accomplice's framing
        # included), which start/resume carry to the SDK.
        developer_instructions = (
            "\n\n".join(
                part
                for part in (
                    self.config.developer_instructions,
                    instructions if isinstance(instructions, str) else None,
                    invocation.project_context,
                    invocation.habitat.environment_instruction,
                    octomate_instructions()
                    if self.gateway and isinstance(invocation.habitat, HostedHabitat)
                    else None,
                )
                if part
            )
            or None
        )

        personality = (
            Personality(self.config.personality)
            if self.config.personality is not None
            else None
        )
        if self.config.summary is None:
            summary: ReasoningSummary | None = None
        elif self.config.summary == "none":
            summary = ReasoningSummary("none")
        else:
            summary = ReasoningSummary(ReasoningSummaryValue(self.config.summary))

        run_cwd = str(invocation.cwd)

        async with (
            contextlib.AsyncExitStack() as resources,
            contextlib.AsyncExitStack() as controls,
        ):
            resources.enter_context(
                codex_logfire.span(
                    "CodexTentacle {agent_id} {run_name} [{conversation_address}]",
                    agent_id=self.id,
                    run_name=run_name or self.id,
                    conversation_address=str(conversation_address),
                    invocation_id=invocation.id,
                    thread_id=invocation.thread_id,
                    conversation_id=conversation.id,
                    native_thread_id=conversation.external_id,
                    habitat=invocation.habitat.id,
                    cwd=run_cwd,
                    **agent_input_message_attributes(user_prompt),
                )
            )
            await resources.enter_async_context(
                self.conversation_locks.hold(str(conversation.id))
            )
            conversation = await self.conversations.get(
                conversation.id, with_runs=False
            )
            effort = await self.resolve_effort(
                conversation, model=sdk_model, effort=effort
            )
            turn_effort = (
                ReasoningEffort(effort) if effort is not None else self.config.effort
            )
            permission_mode = (
                conversation.permission_mode or self.config.permission_mode
            )
            self.check_permission_mode(permission_mode)
            sandbox = (
                Sandbox.full_access
                if permission_mode == "full_access"
                else Sandbox.workspace_write
            )
            approval_mode = (
                ApprovalMode.auto_review
                if permission_mode == "auto_review"
                else ApprovalMode.deny_all
                if permission_mode == "full_access" or not interactive
                else None
            )
            self.commands.invalidate(agent_id=self.id, conversation_id=conversation.id)
            session = self.gateway_manager.get(conversation.id)
            environment = await resources.enter_async_context(
                self.ink.workspace(invocation, sandbox)
            )
            gateway_url, api_key = await self.driven_mcp(invocation)
            codex_thread, opened = await self.ink.open_thread(
                habitat=invocation.habitat,
                home=invocation.home,
                env=invocation.habitat.environment,
                thread_id=conversation.external_id,
                conversation_id=conversation.id,
                gateway_url=gateway_url,
                api_key_id=api_key.runtime_nonce if api_key is not None else None,
                mcp_bearer=api_key.bearer if api_key is not None else None,
                cwd=run_cwd,
                additional_dirs=list(map(str, invocation.writable_dirs)),
                approval_mode=approval_mode,
                base_instructions=self.config.base_instructions,
                developer_instructions=developer_instructions,
                ephemeral=self.config.ephemeral,
                model=sdk_model,
                model_provider=self.provider if sdk_model is not None else None,
                personality=personality,
                sandbox=sandbox,
                environment=environment,
            )
            codex_thread_id = codex_thread.id
            await resources.enter_async_context(self.driving(codex_thread_id))
            if not self.config.ephemeral:
                resources.push_async_callback(
                    self.ink.release_thread, codex_thread_id, conversation.id
                )
            if conversation.external_id != codex_thread_id:
                await self.conversations.set_external_id(conversation, codex_thread_id)
                conversation = await self.conversations.get(
                    conversation.id, with_runs=False
                )
            interjections = Interjections[Notification]()
            self.bridge_contexts[codex_thread_id] = CodexBridgeContext(
                conversation=conversation,
                session_allowed=set(conversation.allowed_tools),
                suspender=deferred_suspender,
                interjections=interjections,
            )
            resources.callback(self.bridge_contexts.pop, codex_thread_id, None)
            if approval is not None:
                await self.ink.approve_denied_action(codex_thread_id, approval)
            invocation.interruption.check()
            turn = await self.ink.start_turn(
                codex_thread,
                native_input if native_input is not None else prompt_text,
                approval_mode=approval_mode,
                sandbox=sandbox,
                cwd=run_cwd,
                effort=turn_effort,
                model=sdk_model,
                output_schema=output_schema,
                personality=personality,
                summary=summary,
                review=review,
                environment=environment,
            )
            naming_task = None
            if (
                conversation.parent_conversation_id is None
                and not conversation.name
                and not (opened.name or "").strip()
                and prompt_text.strip()
                and deferred_tool_results is None
                and review is None
                and approval is None
            ):
                naming_task = asyncio.create_task(
                    self.ink.generate_thread_title(opened, prompt_text)
                )
                resources.push_async_callback(
                    asyncio.gather, naming_task, return_exceptions=True
                )
                resources.callback(naming_task.cancel)

            async def interrupt() -> None:
                try:
                    await turn.interrupt()
                except InvalidRequestError as error:
                    if (
                        error.code != -32600
                        or error.message != "no active turn to interrupt"
                    ):
                        raise
                    # Completion can win the RPC race; consume its terminal event.

            completed_items: list[ThreadItem] = []
            resources.push_async_callback(
                self.capture_compactions,
                conversation,
                thread_id=codex_thread_id,
                turn_id=turn.id,
                items=completed_items,
                trigger="auto",
                happened_at=None,
            )
            # Closed with the turn's other resources, so its reader never outlives it.
            notifications = await resources.enter_async_context(
                contextlib.aclosing(interjections.around(turn.stream()))
            )
            interrupted = False
            async for notification in notifications:
                if isinstance(
                    notification, ActionBatchEvent | ActionBatchAnsweredEvent
                ):
                    # A batch the turn paused on, or its answer, for whoever draws the run.
                    yield notification
                    continue
                if (
                    isinstance(notification.payload, TurnStartedNotification)
                    and notification.payload.thread_id == codex_thread_id
                    and notification.payload.turn.id == turn.id
                ):
                    # turn/start acknowledges submission before the turn accepts controls.
                    controls.enter_context(self.track_turn(invocation.id, turn))
                    await controls.enter_async_context(
                        invocation.interruption.handling(interrupt)
                    )
                    yield RunReadyEvent()
                elif (
                    isinstance(notification.payload, TurnCompletedNotification)
                    and notification.payload.thread_id == codex_thread_id
                    and notification.payload.turn.id == turn.id
                ):
                    await controls.aclose()
                if isinstance(notification.payload, ItemCompletedNotification):
                    completed_items.append(notification.payload.item)
                    await self.capture_compactions(
                        conversation,
                        thread_id=notification.payload.thread_id,
                        turn_id=notification.payload.turn_id,
                        items=[notification.payload.item],
                        trigger="auto",
                        happened_at=datetime.fromtimestamp(
                            notification.payload.completed_at_ms / 1000, UTC
                        ),
                    )
                artifacts = await self.capture_html(
                    notification,
                    workspace=invocation.workspace.path,
                    session=session,
                    address=conversation_address,
                    thread_id=conversation.thread_id,
                )
                if (
                    isinstance(notification.payload, ItemCompletedNotification)
                    and notification.payload.item.root.id not in artifact_messages
                ):
                    artifacts.extend(
                        await self.capture_mcp_app(
                            notification.payload,
                            session=session,
                            address=conversation_address,
                            thread_id=conversation.thread_id,
                        )
                    )
                if artifacts:
                    payload = notification.payload
                    assert isinstance(payload, ItemCompletedNotification)
                    artifact_messages[payload.item.root.id] = [
                        event.message_id for event in artifacts
                    ]
                if (
                    isinstance(notification.payload, ItemCompletedNotification)
                    and isinstance(
                        item := notification.payload.item.root, McpToolCallThreadItem
                    )
                    and item.server == "octomate_driven"
                    and item.result is not None
                    and (
                        reference := McpAppResultMeta.model_validate(
                            item.result.field_meta or {}
                        )
                    ).artifact_message_id
                    is not None
                ):
                    artifact_messages[item.id] = [reference.artifact_message_id]
                for event in chain(accumulator.consume(notification), artifacts):
                    yield event
                if (
                    isinstance(notification.payload, ItemCompletedNotification)
                    and isinstance(
                        item := notification.payload.item.root, AgentMessageThreadItem
                    )
                    and item.questions
                ):
                    yield await self.present_async_questions(
                        item, suspender=deferred_suspender
                    )
                if (
                    not interrupted
                    and session is not None
                    and isinstance(session.decision, TeleportDecision)
                ):
                    # Stop here so the graph can move and resume the conversation.
                    interrupted = True
                    await turn.interrupt()
            try:
                await self.sync_session_name(
                    conversation,
                    codex_thread,
                    naming_task
                    if accumulator.turn_status == TurnStatus.completed
                    else None,
                )
            except Exception:
                logger.warning(
                    "Codex session name sync failed for %s",
                    codex_thread_id,
                    exc_info=True,
                )

            run_id = str(uuid7())
            recorded_run = await self.conversations.record_agent_run(
                conversation,
                run_id=run_id,
                messages=accumulator.messages,
                name=run_name,
                model_name=opened.model,
                context_window=accumulator.context_window,
                context_used=accumulator.context_used,
                permission_mode=permission_mode,
                cwd=Path(run_cwd),
                external_id=codex_thread_id,
                native_turn_id=accumulator.turn_id,
                parent_run_id=invocation.parent_run_id,
                parent_tool_call_id=invocation.parent_tool_call_id,
            )
        if any(
            isinstance(item.root, ContextCompactionThreadItem)
            for item in completed_items
        ):
            await self.conversations.record_native_memberships(
                conversation, codex_thread_id
            )
        if artifact_messages:
            assert recorded_run is not None
            responses = {
                message.provider_response_id: message
                for message in recorded_run.messages
                if isinstance(message, ModelResponse)
            }
            for item_id, message_ids in artifact_messages.items():
                await self.threads.bind_messages(
                    message_ids,
                    responses[item_id].id,
                    kind="assistant_reply",
                    run_id=recorded_run.id,
                )
        if source_thread_message_ids:
            if recorded_run is None:
                raise RuntimeError(
                    "prompt-source bindings require a persisted Codex run"
                )
            prompt_request = next(
                (
                    message
                    for message in recorded_run.messages
                    if isinstance(message, ModelRequest) and message.role == "user"
                ),
                None,
            )
            if prompt_request is None:
                raise RuntimeError(
                    "prompt-source bindings require a persisted user ModelRequest"
                )
            source_message_ids = list(source_thread_message_ids)
            await self.threads.bind_messages(
                source_message_ids,
                prompt_request.id,
                kind="request_source",
                run_id=recorded_run.id,
            )
            source_thread = await self.threads.ensure(
                source_thread_address or conversation_address
            )
            await self.threads.advance_prompt_cursor(
                source_thread,
                source_message_ids[-1],
            )
        invocation.interruption.check()
        if accumulator.turn_status == TurnStatus.failed:
            raise AgentRunError(accumulator.turn_error or "Codex turn failed")
        moving = session.decision if session is not None else None
        if isinstance(moving, TeleportDecision):
            if deferred_suspender is None:
                raise RuntimeError(
                    "a teleport mid-run needs a suspender to end the turn through"
                )
            requests = moving.deferral(str(uuid7()))
            await deferred_suspender.suspend(requests)
            # The deferral rides the str-typed stream as a structured result does.
            yield AgentRunResultEvent(
                cast(
                    "AgentRunResult[str]",
                    accumulator.build_deferred_result(
                        requests, run_id=run_id, conversation_id=str(conversation.id)
                    ),
                )
            )
            return
        if output_adapter is not None:
            structured = accumulator.build_structured_result(
                output_adapter,
                run_id=run_id,
                conversation_id=str(conversation.id),
            )
            yield AgentRunResultEvent(cast("AgentRunResult[str]", structured))
        else:
            yield AgentRunResultEvent(
                accumulator.build_result(
                    run_id=run_id,
                    conversation_id=str(conversation.id),
                )
            )

    def extract_mcp_app_call_identity(self, meta: JsonObject) -> NativeAppCall | None:
        match meta:
            case {
                "threadId": str() as session,
                "callId": str() as call,
                "x-codex-turn-metadata": {"turn_id": str() as turn},
            } if session and call and turn:
                item = meta.get("itemId")
                return NativeAppCall(
                    agent_id=self.id,
                    session_id=session,
                    run_id=turn,
                    call_id=call,
                    item_id=item if isinstance(item, str) else None,
                )
            case _:
                return None

    async def capture_mcp_app(
        self,
        payload: ItemCompletedNotification,
        *,
        session: OctomateSession | None,
        address: ChannelAddress,
        thread_id: UUID7,
    ) -> list[ArtifactAvailableEvent]:
        """Capture a Codex-owned app's UI and complete invocation for offline replay.

        Octomate's MCP proxy already captures its own apps. Read other resources
        through the originating Codex connection, retaining the UI policy while
        keeping HTML in owned file storage. No tools are executed during capture.
        """
        item = payload.item.root
        if (
            not isinstance(item, McpToolCallThreadItem)
            or item.server == "octomate_driven"
        ):
            return []
        resource = await self.ink.app_resource(payload.thread_id, item)
        if resource is None:
            return []
        if (
            session is None
            or session.user_profile is None
            or session.user_profile.user_id is None
        ):
            raise ValueError("MCP app capture requires a registered artifact owner")
        channel = session.channels.get(address.channel_tentacle_id)
        if channel is None:
            raise ValueError("MCP app capture requires the run's channel")
        assert item.result is not None
        invocation = McpAppInvocation.model_validate(
            {
                "provider_name": item.server,
                "resource_uri": resource.uri,
                "arguments": item.arguments,
                "result": item.result.model_dump(mode="json", by_alias=True),
            }
        )
        with BytesIO(resource.html.encode("utf-8")) as source:
            stored = await self.files.write(
                UploadFile(
                    source,
                    filename="widget.html",
                    headers=Headers({"content-type": "text/html; charset=utf-8"}),
                ),
                owner_id=session.user_profile.user_id,
            )
        message = await self.threads.record_artifact(
            thread_id,
            McpAppArtifact(
                owner_id=session.user_profile.user_id,
                title=item.tool,
                source=CapturedMcpAppSource(file_id=stored.id, ui=resource.ui),
                invocation=invocation,
            ),
            sender=channel.self_profile,
            agent_tentacle_id=self.id,
        )
        return [
            ArtifactAvailableEvent(
                message_id=message.id, artifact_id=message.artifact_id
            )
        ]

    async def capture_html(
        self,
        notification: Notification,
        *,
        workspace: Path,
        session: OctomateSession | None,
        address: ChannelAddress,
        thread_id: UUID7,
    ) -> list[ArtifactAvailableEvent]:
        """Snapshot explicitly referenced HTML before the driven workspace closes.

        Ownership comes from the run's authenticated session, never the reference.
        Invalid references fail the run; raw paths are not fetched by the browser.
        """
        payload = notification.payload
        if not isinstance(payload, ItemCompletedNotification):
            return []
        item = payload.item.root
        if not isinstance(item, AgentMessageThreadItem):
            return []
        references = list(VISUALIZATION_REFERENCE.finditer(item.text))
        if not references:
            return []
        if (
            session is None
            or session.user_profile is None
            or session.user_profile.user_id is None
        ):
            raise ValueError("HTML capture requires a registered artifact owner")
        channel = session.channels.get(address.channel_tentacle_id)
        if channel is None:
            raise ValueError("HTML capture requires the run's channel")
        events = []
        captured: set[Path] = set()
        for match in references:
            reference = HtmlReference.model_validate_json(match[1])
            if reference.path in captured:
                continue
            html = await asyncio.to_thread(reference.read, workspace)
            with BytesIO(html.encode("utf-8")) as source:
                uploaded = UploadFile(
                    source,
                    filename=reference.path.name,
                    headers=Headers({"content-type": "text/html; charset=utf-8"}),
                )
                stored = await self.files.write(
                    uploaded, owner_id=session.user_profile.user_id
                )
            message = await self.threads.record_artifact(
                thread_id,
                HtmlArtifact(
                    owner_id=session.user_profile.user_id,
                    title=reference.title or reference.path.stem,
                    mode=reference.mode,
                    file_id=stored.id,
                ),
                sender=channel.self_profile,
                agent_tentacle_id=self.id,
            )
            captured.add(reference.path)
            events.append(
                ArtifactAvailableEvent(
                    message_id=message.id, artifact_id=message.artifact_id
                )
            )
        return events

    @overload
    async def run(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        source_thread_address: ChannelAddress | None = None,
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
        source_thread_address: ChannelAddress | None = None,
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
        source_thread_address: ChannelAddress | None = None,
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
                source_thread_address=source_thread_address,
                source_thread_message_ids=source_thread_message_ids,
                run_name=run_name,
                output_type=output_type,
                model=model,
                effort=effort,
                interactive=interactive,
                instructions=instructions,
                capabilities=capabilities,
                deferred_tool_results=deferred_tool_results,
                deferred_suspender=deferred_suspender,
            )
        ):
            if isinstance(event, AgentRunResultEvent):
                result = event.result
        if result is None:
            raise RuntimeError("Codex run completed without a result")
        if output_type is not None:
            return cast("AgentRunResult[RunOutputDataT]", result)
        # ty loses the stream's output type when narrowing with isinstance.
        return result  # ty: ignore[unsound-return]

    @overload
    def run_stream_events(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        source_thread_address: ChannelAddress | None = None,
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
        source_thread_address: ChannelAddress | None = None,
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
        source_thread_address: ChannelAddress | None = None,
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
                    source_thread_address=source_thread_address,
                    source_thread_message_ids=source_thread_message_ids,
                    run_name=run_name,
                    output_type=output_type,
                    model=model,
                    effort=effort,
                    interactive=interactive,
                    instructions=instructions,
                    capabilities=capabilities,
                    deferred_tool_results=deferred_tool_results,
                    deferred_suspender=deferred_suspender,
                )
            )
        )
