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
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cached_property
from itertools import chain
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    ClassVar,
    Unpack,
    cast,
)

import yarl
from anyio.abc import ObjectSendStream
from fastapi import (
    APIRouter,
    Depends,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
    WebSocketException,
)
from fastapi.responses import JSONResponse
from httpx2 import URL
from octomate_protocol.stream import (
    StreamEof,
    StreamHello,
    StreamLine,
    StreamOpenSubagent,
    StreamSnapshotCursor,
    StreamSubagentOpened,
    StreamWelcome,
)
from openai_codex import (
    AsyncThread,
    AsyncTurnHandle,
    InputItem,
)
from openai_codex.errors import InvalidRequestError
from openai_codex.generated.v2_all import (
    AgentMessageThreadItem,
    ContextCompactionThreadItem,
    ItemCompletedNotification,
    ItemGuardianApprovalReviewCompletedNotification,
    McpToolCallThreadItem,
    ReviewTarget,
    ThreadItem,
    TurnCompletedNotification,
    TurnStartedNotification,
    TurnStatus,
)
from openai_codex.models import Notification
from pydantic import UUID7, TypeAdapter, ValidationError
from pydantic_ai import (
    AgentCapability,
    AgentRunResult,
    AgentRunResultEvent,
)
from pydantic_ai.agent.abstract import (
    AgentInstructions,
    RunOutputDataT,
)
from pydantic_ai.exceptions import AgentRunError
from pydantic_ai.messages import TextContent, UserContent
from pydantic_ai.models import parse_model_id
from pydantic_ai.output import OutputSpec
from pydantic_ai.tools import DeferredToolRequests, DeferredToolResults
from rich.style import Style
from uuid_utils.compat import uuid7

from octomate.config.agents import CodexConfig
from octomate.config.habitat import HabitatMode
from octomate.events import (
    ActionBatchAnsweredEvent,
    ActionBatchEvent,
    RunReadyEvent,
)
from octomate.managers.invocation import Invocation
from octomate.mcp.reh import RehMcpGateway
from octomate.mcp.server import OCTOMATE_MCP_PATH
from octomate.nerve import Impulse
from octomate.schemas.auth import RuntimeApiKey
from octomate.schemas.commands import (
    CommandCatalog,
    CommandContext,
    CommandDescriptor,
    CommandIntent,
    CommandOutcome,
)
from octomate.schemas.conversation import (
    ChannelAddress,
    Conversation,
)
from octomate.schemas.files import FileVariant, Jsonl
from octomate.schemas.mcp import McpAppResultMeta, NativeAppCall
from octomate.schemas.messages import ModelResponse
from octomate.schemas.runs import ExternalAgentRun
from octomate.schemas.triage import TeleportDecision
from octomate.schemas.user import UserProfile
from octomate.streaming.files import FileTransferError, FileTransferSlot
from octomate.telemetry import (
    agent_input_message_attributes,
    codex_logfire,
)
from octomate.tentacles.agent import (
    AgentDeps,
    AgentTentacle,
    DrivingTrait,
    NativeTrait,
    RunOptions,
    TranscriptTrait,
)
from octomate.tentacles.deferred import DeferredSuspender, Interjections
from octomate.tentacles.hooks import hook_guard, hook_sender
from octomate.tentacles.locks import SessionLocks
from octomate.tentacles.stream import ReactStreamEvent
from octomate.types.compactions import CompactionTrigger
from octomate.types.json import JsonObject
from octomate.types.model import ModelCatalog, ModelMeta
from octomate.types.permissions import PermissionMode
from tentacles.codex.adapter import (
    CodexRunAccumulator,
    json_object_adapter,
)
from tentacles.codex.artifacts import CodexArtifacts
from tentacles.codex.commands import CodexCommands
from tentacles.codex.deferrals import CodexBridgeContext, CodexDeferrals
from tentacles.codex.hooks import CodexHookInput
from tentacles.codex.ingest import CodexHookIngest
from tentacles.codex.ink import CodexInk
from tentacles.codex.tailer import CodexTranscriptTailer, TailState
from tentacles.codex.transcript import SessionMetadata, rollout_line_adapter

if TYPE_CHECKING:
    from octomate.base import Octomate

logger = logging.getLogger(__name__)


@dataclass
class CodexTentacle(
    AgentTentacle[str, AgentDeps], DrivingTrait, NativeTrait, TranscriptTrait
):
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
    habitable: ClassVar[tuple[HabitatMode, ...]] = ("native", "workspace", "hosted")
    requires_os_sandbox: ClassVar[bool] = True
    # OpenAI's own green, so Codex's lines read as Codex's in a console it shares
    # with every other tentacle.
    brand_color: ClassVar[Style | None] = Style(color="#10A37F", bold=True)
    default_icon_url: ClassVar[yarl.URL | None] = yarl.URL("/agent-icons/openai.svg")

    id: str = field(default=type, init=False)
    config: CodexConfig = field(init=False)  # ty: ignore[incompatible-mutable-override]
    ink: CodexInk = field(init=False, repr=False)  # ty: ignore[incompatible-mutable-override]
    commands: CodexCommands = field(init=False, repr=False)
    deferrals: CodexDeferrals = field(init=False, repr=False)
    artifacts: CodexArtifacts = field(init=False, repr=False)
    live_turns: dict[UUID7, AsyncTurnHandle] = field(default_factory=dict, init=False)
    conversation_locks: SessionLocks = field(default_factory=SessionLocks, init=False)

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

    description: str = (
        "Codex coding agent for repository-aware software engineering tasks."
    )

    async def apply_permission_mode(
        self, conversation: Conversation, mode: str
    ) -> None:
        # A first run may have assigned its native ID since the caller loaded it.
        current = await self.deps.conversations.get(conversation.id, with_runs=False)
        if current.external_id is None:
            return
        await self.ink.set_permission_mode(
            current.external_id,
            conversation_id=current.id,
            mode=mode,
        )

    def __init__(
        self,
        octomate: Octomate,
        *,
        config: CodexConfig,
        deps: AgentDeps,
        description: str | None = None,
    ) -> None:
        super().__init__(
            id=self.id,
            octomate=octomate,
            config=config,
            deps=deps,
        )
        self.description = description or self.description
        self.live_turns = {}
        self.conversation_locks = SessionLocks()
        self.session_locks = SessionLocks()
        self.session_tailer = CodexTranscriptTailer(
            agent_tentacle_id=self.id,
            conversations=self.deps.conversations,
            files=self.deps.files,
            threads=self.deps.threads,
            users=self.deps.users,
            locks=self.session_locks,
        )
        self.session_ingest = CodexHookIngest(
            self.session_tailer,
            self.session_locks,
            conversations=self.deps.conversations,
            threads=self.deps.threads,
        )
        self.deferrals = CodexDeferrals(self)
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
            handler=self.deferrals.handle_request,
            commands=self.deps.commands,
        )
        self.commands = CodexCommands(self)
        self.artifacts = CodexArtifacts(self)

    @cached_property
    def hook_router(self) -> APIRouter:
        """The hook pipe native Codex sessions POST their events into, and the stream
        endpoint every session's client-side tail feeds raw rollout lines through
        (`octomate codex tail`) — the server never reads a rollout from disk, this
        machine's sessions included. The guard covers the websocket too: FastAPI
        runs router dependencies at the handshake, so a bad bearer is denied with
        the same 401 before any socket opens. Both routes check the verified
        profile against the native session's owner before changing its state."""
        verifier = hook_guard(self.deps.bearers)
        resolve_sender = hook_sender(self.deps.users, self.id, verifier)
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
        state.once = hello.once

        async def events() -> AsyncGenerator[ReactStreamEvent[str]]:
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
                while not self.closing and (
                    turn := await state.next_turn(source, threads=self.deps.threads)
                ):
                    await self.siphon.sense(state.awake_signal, source=turn)
            await self.session_tailer.flush_compactions(state)
        finally:
            await state.flush_replay(self.deps.threads)
            self.session_tailer.detach_remote(state)
        with contextlib.suppress(Exception):
            await websocket.close()

    async def upload_lines(
        self,
        websocket: WebSocket,
        hello: StreamHello,
        state: TailState,
        offsets: dict[UUID7, int],
    ) -> AsyncGenerator[tuple[str | None, StreamLine]]:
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
            stored = await self.deps.conversations.store_transcript(
                upload,
                start,
                conversation=conversation,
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
            stored_file = None
            if conversation.transcript_file_id is not None:
                if sender.user_id is None:
                    raise FileTransferError("Stored transcripts require an owner")
                stored_file = await self.deps.files.verified(
                    conversation.transcript_file_id, owner_id=sender.user_id
                )
                if (
                    hello.first_line
                    and (
                        branch := SessionMetadata.branch_target(
                            hello.first_line, hello.session_id, stored_file.size
                        )
                    )
                    is not None
                ):
                    async with self.deps.files.content(
                        stored_file, end=branch[2].end_byte_offset
                    ) as chunks:
                        if await SessionMetadata.branches_from_stream(
                            hello.first_line,
                            chunks,
                            stored_size=stored_file.size,
                            session_id=hello.session_id,
                        ):
                            replacement = hello.first_line.encode() + b"\n"
                            stored_file = None

            committed_end = max(
                (
                    run.end_offset or 0
                    for run in conversation.runs
                    if isinstance(run, ExternalAgentRun)
                ),
                default=0,
            )
            fast_skip = (
                hello.once
                and stored_file is not None
                and hello.catchup_end <= stored_file.size
                and hello.catchup_end <= committed_end
            )
            if fast_skip and stored_file is not None:
                state.catchup_end = max(state.catchup_end, stored_file.size)
                slot.offset = stored_file.size
                slot.stored_offset = stored_file.size
                offsets[conversation.id] = slot.offset
                welcome_transcript = None
            else:
                digest = hashlib.sha256()
                if stored_file is not None:
                    state.catchup_end = max(state.catchup_end, stored_file.size)
                    remainder = b""
                    async with self.deps.files.content(stored_file) as chunks:
                        async for chunk in chunks:
                            digest.update(chunk)
                            lines = (remainder + chunk).split(b"\n")
                            remainder = lines.pop()
                            for raw in lines:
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
                    slot.stored_offset = stored_file.size
                offsets[conversation.id] = slot.offset
                welcome_transcript = (
                    StreamSnapshotCursor(
                        offset=slot.stored_offset,
                        sha256=digest.hexdigest(),
                    )
                    if slot.persist is not None
                    else None
                )
            await websocket.send_text(
                StreamWelcome(
                    conversation_id=conversation.id,
                    offsets=offsets,
                    transcript=welcome_transcript,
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
                if fast_skip:
                    raise FileTransferError(
                        "One-shot backfill cannot send lines past an already-complete transcript"
                    )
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
        thread = await self.deps.threads.get(source.thread_id, with_messages=False)
        if thread is None or thread.kind != "native_thread":
            raise ValueError("Transcript imports require a tailed thread")
        if source.transcript_file_id is None or source.external_id is None:
            raise ValueError("Native Codex history has not been uploaded")
        data = await self.deps.files.read(source.transcript_file_id, owner_id=owner_id)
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
                and closing.payload.get("turn_id") == (run.native_turn_id or run.id)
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

    async def fork_session(self, source: Conversation, invocation: Invocation) -> str:
        async with self.conversation_locks.hold(str(source.id)):
            return await self.ink.fork_session(
                source.external_id,
                cwd=invocation.cwd,
                habitat=invocation.habitat,
                home=invocation.home,
                env=invocation.environment,
                provider=invocation.provider,
            )

    async def fork_transcript(
        self, source: Conversation, invocation: Invocation
    ) -> Conversation:
        """Import an owner's completed native history and fork it into an empty target."""
        target = invocation.conversation
        owner_id = invocation.owner_id
        if owner_id is None:
            raise ValueError("A native fork requires a registered owner")
        conversations = self.deps.conversations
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
            async with (
                self.deps.files.partial_copy(
                    source.transcript_file_id,
                    end=completed_run.end_offset,
                    owner_id=owner_id,
                    media_type="application/jsonl",
                ) as snapshot,
                self.ink.import_transcript(
                    data,
                    provider=invocation.provider,
                    external_id=source.external_id,
                    owner_id=owner_id,
                    habitat=invocation.habitat,
                    home=invocation.home,
                    env=invocation.environment,
                ) as imported_id,
            ):
                external_id = await self.ink.fork_session(
                    imported_id,
                    provider=invocation.provider,
                    cwd=invocation.cwd,
                    habitat=invocation.habitat,
                    home=invocation.home,
                    env=invocation.environment,
                    last_turn_id=completed_run.native_turn_id or completed_run.id,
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
        return await self.commands.probe(context)

    def needs_invocation(self, descriptor: CommandDescriptor) -> bool:
        return self.commands.needs_invocation(descriptor)

    def execute_command(
        self,
        context: CommandContext,
        intent: CommandIntent,
        *,
        invocation: Invocation | None,
        deferred_suspender: DeferredSuspender | None = None,
        capabilities: Sequence[AgentCapability[AgentDeps]] | None = None,
    ) -> AsyncGenerator[CommandOutcome | ReactStreamEvent[str]]:
        return self.commands.execute(
            context,
            intent,
            invocation=invocation,
            deferred_suspender=deferred_suspender,
            capabilities=capabilities,
        )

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
            await self.deps.conversations.record_driven_compaction(
                conversation,
                native_session_id=thread_id,
                native_compaction_id=item.id,
                trigger=trigger,
                happened_at=happened_at,
            )
            messages = await self.ink.compaction_messages(thread_id, turn_id, item.id)
            if messages:
                await self.deps.conversations.record_driven_compaction(
                    conversation,
                    native_session_id=thread_id,
                    native_compaction_id=item.id,
                    trigger=trigger,
                    happened_at=happened_at,
                    messages=messages,
                )
                await self.deps.conversations.record_native_memberships(
                    conversation, thread_id
                )

    async def driven_mcp(
        self, invocation: Invocation
    ) -> tuple[str | None, RuntimeApiKey | None]:
        if invocation.habitat.mode == "hosted":
            if not self.config.gateway:
                return None, None
            return await RehMcpGateway.endpoint(self.octomate, invocation), None
        return None, await self.runtime_api_key(invocation.owner_id)

    async def runtime_api_key(self, user_id: uuid.UUID | None) -> RuntimeApiKey | None:
        """Issue credentials only while the native runtime is available."""
        if user_id is not None and self.deps.auth is not None and not self.ink.running:
            raise RuntimeError("Codex runtime is not running")
        return await super().runtime_api_key(user_id)

    def runtime_model(self, name: str) -> str:
        return parse_model_id(name)[1]

    async def discover_models(self) -> None:
        catalog = await self.ink.models(
            discover_provider=self.deps.providers.host_provider(self.id) is not None
        )
        models: dict[str, ModelMeta] = {}
        for model in catalog.models:
            key = f"{catalog.namespace}:{model.model}"
            efforts = tuple(
                option.reasoning_effort.value
                for option in model.supported_reasoning_efforts
            )
            default = (
                self.config.effort
                or catalog.configured_effort
                or model.default_reasoning_effort
            ).value
            models[key] = ModelMeta(
                model.description or model.display_name,
                efforts,
                default if default in efforts else None,
            )
        detected = self.deps.providers.register_models(
            self.id,
            ModelCatalog(
                models,
                default_model=f"{catalog.namespace}:{catalog.default_model}"
                if catalog.default_model is not None
                else None,
            ),
        )
        detected.name = catalog.namespace
        if detected.available:
            detected.base_url = catalog.base_url
            if catalog.namespace != "openai":
                detected.auth_type = None

    async def teardown(self) -> None:
        await self.session_tailer.shutdown()
        self.deferrals.contexts.clear()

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
    ) -> bool:
        turn = self.live_turns.get(invocation.id)
        if turn is None:
            return False
        await turn.steer(
            prompt if isinstance(prompt, str) else self.ink.prepare_prompt(prompt)
        )
        return True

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
        await self.deps.conversations.set_name(conversation, name)
        if conversation.parent_conversation_id is not None:
            return
        thread = await self.deps.threads.get(
            conversation.thread_id, with_messages=False
        )
        if thread is None:
            raise ValueError(f"unknown thread {conversation.thread_id}")
        await self.deps.threads.rename(thread, name)

    async def _iter_events(
        self,
        user_prompt: str | Sequence[UserContent] | None,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        source_thread_message_ids: Sequence[UUID7] | None = None,
        run_name: str | None,
        output_type: OutputSpec[RunOutputDataT] | None = None,
        interactive: bool = True,
        instructions: AgentInstructions[AgentDeps] = None,
        capabilities: Sequence[AgentCapability[AgentDeps]] | None = None,
        deferred_tool_results: DeferredToolResults | None = None,
        deferred_suspender: DeferredSuspender | None = None,
        native_input: list[InputItem] | None = None,
        review: ReviewTarget | None = None,
        approval: ItemGuardianApprovalReviewCompletedNotification | None = None,
    ) -> AsyncGenerator[ReactStreamEvent[str]]:
        sdk_model = invocation.model_name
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
        extra_instructions = instructions if isinstance(instructions, str) else None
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
            conversation = await self.deps.conversations.get(
                conversation.id, with_runs=False
            )
            permission_mode = conversation.permission_mode or invocation.permission_mode
            self.deps.commands.invalidate(
                agent_id=self.id, conversation_id=conversation.id
            )
            session = self.deps.gateway.get(conversation.id)
            environment = await resources.enter_async_context(
                self.ink.workspace(invocation, permission_mode=permission_mode)
            )
            gateway_url, api_key = await self.driven_mcp(invocation)
            codex_thread, opened = await self.ink.open_thread(
                invocation=invocation,
                thread_id=conversation.external_id,
                conversation_id=conversation.id,
                gateway_url=gateway_url,
                api_key=api_key,
                model=sdk_model,
                permission_mode=permission_mode,
                interactive=interactive,
                instructions=extra_instructions,
                environment=environment,
            )
            codex_thread_id = codex_thread.id
            await resources.enter_async_context(self.driving(codex_thread_id))
            if not self.config.ephemeral:
                resources.push_async_callback(
                    self.ink.release_thread, codex_thread_id, conversation.id
                )
            if conversation.external_id != codex_thread_id:
                await self.deps.conversations.set_external_id(
                    conversation, codex_thread_id
                )
                conversation = await self.deps.conversations.get(
                    conversation.id, with_runs=False
                )
            interjections = Interjections[Notification]()
            self.deferrals.contexts[codex_thread_id] = CodexBridgeContext(
                conversation=conversation,
                session_allowed=set(conversation.allowed_tools),
                suspender=deferred_suspender,
                interjections=interjections,
            )
            resources.callback(self.deferrals.contexts.pop, codex_thread_id, None)
            if approval is not None:
                await self.ink.approve_denied_action(codex_thread_id, approval)
            invocation.interruption.check()
            turn = await self.ink.start_turn(
                codex_thread,
                native_input if native_input is not None else prompt_text,
                permission_mode=permission_mode,
                interactive=interactive,
                cwd=run_cwd,
                effort=invocation.effort,
                model=sdk_model,
                output_schema=output_schema,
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
                artifacts = await self.artifacts.capture_html(
                    notification,
                    workspace=invocation.workspace,
                    session=session,
                    address=conversation_address,
                    thread_id=conversation.thread_id,
                )
                if (
                    isinstance(notification.payload, ItemCompletedNotification)
                    and notification.payload.item.root.id not in artifact_messages
                ):
                    artifacts.extend(
                        await self.artifacts.capture_mcp_app(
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
                    yield await self.deferrals.present_async_questions(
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
            recorded_run = await self.deps.conversations.record_agent_run(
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
            await self.deps.conversations.record_native_memberships(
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
                await self.deps.threads.bind_messages(
                    message_ids,
                    responses[item_id].id,
                    kind="assistant_reply",
                    run_id=recorded_run.id,
                )
        await self.deps.threads.bind_prompt_sources(
            source_thread_message_ids,
            run_id=run_id,
            messages=recorded_run.messages if recorded_run is not None else None,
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
        return self.artifacts.extract_mcp_app_call_identity(meta)

    def stream_turn(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        output_type: OutputSpec[RunOutputDataT] | None = None,
        **options: Unpack[RunOptions[AgentDeps]],
    ) -> AsyncGenerator[ReactStreamEvent[str | RunOutputDataT]]:
        return self.observe_run(
            self._iter_events(
                user_prompt,
                conversation_address=options["conversation_address"],
                invocation=options["invocation"],
                source_thread_message_ids=options.get("source_thread_message_ids"),
                run_name=options.get("run_name"),
                output_type=output_type,
                interactive=options.get("interactive", True),
                instructions=options.get("instructions"),
                capabilities=options.get("capabilities"),
                deferred_tool_results=options.get("deferred_tool_results"),
                deferred_suspender=options.get("deferred_suspender"),
            )
        )
