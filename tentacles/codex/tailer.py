"""Assembly of native Codex turns from a streamed rollout.

Lines streamed in by `octomate codex tail` feed `CodexTranscriptTailer`, which
commits each completed turn as an `ExternalAgentRun`.
"""

from __future__ import annotations

import asyncio
import logging
import shlex
from collections.abc import AsyncGenerator, Iterator
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal, TypedDict

from anyio.abc import ObjectSendStream
from octomate_protocol.visualizations import HtmlSnapshot
from pydantic import UUID7, TypeAdapter, ValidationError
from pydantic_ai import AgentRunResult
from pydantic_ai._agent_graph import GraphAgentState
from pydantic_ai.messages import (
    AgentStreamEvent,
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    NativeToolCallPart,
    NativeToolReturnPart,
    PartEndEvent,
    PartStartEvent,
    TextContent,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.usage import RequestUsage, RunUsage
from uuid_utils import UUID

from octomate.events import (
    ArtifactAvailableEvent,
    RunActivityChangedEvent,
    RunEndedEvent,
    RunStartedEvent,
    StreamEvents,
)
from octomate.managers.conversation import ConversationManager
from octomate.managers.files import FileManager
from octomate.managers.thread import ThreadManager
from octomate.managers.user import UserManager
from octomate.nerve import Impulse
from octomate.schemas.artifacts import HtmlArtifact
from octomate.schemas.compactions import NativeMessage
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.files import InlineAttachment
from octomate.schemas.runs import ExternalAgentRun
from octomate.schemas.thread import (
    ThreadKey,
)
from octomate.schemas.todos import TodoEntry
from octomate.schemas.user import UserProfile
from octomate.telemetry import codex_logfire
from octomate.tentacles.checklist import NativeChecklist
from octomate.tentacles.locks import SessionLocks
from octomate.tentacles.stream import ReactStreamEvent
from octomate.tentacles.tailer import NativeRun, TranscriptState
from octomate.types.json import JsonObject
from tentacles.codex.adapter import (
    CODEX_PROVIDER_NAME,
    codex_metadata,
    model_json,
)
from tentacles.codex.content import answer_part, prompt_content
from tentacles.codex.html import visualization_text
from tentacles.codex.transcript import (
    CompactedItem,
    CompactionCompletedEvent,
    CompletedCommandItem,
    RolloutLine,
    SessionMetadata,
    TurnPermissions,
    UserMessageIdentities,
    UserMessageItem,
    context_item_id,
    inline_attachment,
    is_injected_message,
    payload_type,
    rollout_line_adapter,
    session_metadata_adapter,
)

logger = logging.getLogger(__name__)

COMMIT_LOCK_TIMEOUT = 30.0


@dataclass
class PendingCompaction:
    """The committed replacement waiting for its native completion item ID."""

    line: RolloutLine
    start: int  # Inclusive byte offset of the replacement record.
    end: int  # Exclusive byte offset of the replacement record.
    last_item_id: str | None


@dataclass
class PendingImagePrompt:
    """A legacy prompt held for one record in case its mirror supplies image bytes."""

    message_id: str
    timestamp: datetime
    text: str | TextContent


class RecordedStep(TypedDict):
    step: str
    status: Literal["pending", "in_progress", "completed"]


class RecordedPlan(TypedDict):
    plan: list[RecordedStep]


recorded_plan_adapter = TypeAdapter(RecordedPlan)


@dataclass
class OpenTurn:
    """The turn being assembled off the stream.

    Opened by a `task_started` line, closed by the `task_complete` or `turn_aborted`
    naming the same turn id.
    """

    turn_id: str
    start_offset: int
    end_offset: int
    timestamp: datetime
    source: str | None
    run_id: str = ""
    model_name: str | None = None
    permission_mode: str | None = None
    messages: list[ModelMessage] = field(default_factory=list)
    answer: str = ""
    checklist: NativeChecklist | None = None
    pending_calls: dict[str, NativeToolCallPart] = field(default_factory=dict)
    usage: RequestUsage | None = None
    part_index: int = 0
    native: NativeRun | None = None
    compacted: bool = False  # A validated compaction completed within this task.
    has_response_items: bool = False  # Includes pending or unsupported model items.
    compaction: PendingCompaction | None = None
    visualizations: dict[int, list[HtmlSnapshot]] = field(
        default_factory=dict
    )  # Snapshots keyed by their model message position.
    unpaired_prompts: list[tuple[str, str, int]] = field(
        default_factory=list
    )  # Source representation and text awaiting their counterpart in a mixed rollout.
    ide_context: str | None = None  # Supplied IDE context awaiting its human prompt.
    pending_image_prompt: PendingImagePrompt | None = None

    def build_result(self, conversation_id: str) -> AgentRunResult[str]:
        usage = RunUsage()
        for message in self.messages:
            if isinstance(message, ModelResponse):
                usage.incr(message.usage)
                usage.requests += 1
        return AgentRunResult(
            output=self.answer,
            _state=GraphAgentState(
                message_history=self.messages,
                usage=usage,
                run_id=self.run_id or self.turn_id,
                conversation_id=conversation_id,
            ),
        )

    def consume_prompt(
        self, line: RolloutLine
    ) -> tuple[str | TextContent, list[InlineAttachment[str]]] | None:
        """Read human input once per source occurrence, pairing mirrored formats.

        Pair across representations rather than deduplicating by text: the user
        can send identical prompts twice in one turn, including while it runs.
        """
        local_images: list[str] = []
        match line.type:
            case "event_msg" if payload_type(line) == "user_message":
                text = line.payload.get("message")
                if not isinstance(text, str):
                    return None
                paths = line.payload.get("local_images")
                if isinstance(paths, list):
                    local_images = [
                        path for path in paths if isinstance(path, str) and path
                    ]
                inline_paths: set[str] = set()
                attachments: list[InlineAttachment[str]] = []
                for media, key in (
                    ("image", "images"),
                    ("audio", "audio"),
                    ("video", "videos"),
                    ("file", "files"),
                ):
                    urls = line.payload.get(key)
                    if not isinstance(urls, list):
                        continue
                    attachments.extend(
                        file
                        for i, url in enumerate(urls, start=1)
                        if isinstance(url, str)
                        and (file := inline_attachment(media, url, i))
                    )
            case "response_item" if line.payload.get("role") == "user":
                try:
                    item = UserMessageItem.model_validate(line.payload)
                except ValidationError:
                    return None
                kinds = item.metadata.content_item_kinds
                if item.metadata.turn_id != self.turn_id or len(kinds) != len(
                    item.content
                ):
                    return None
                for part, kind in zip(item.content, kinds, strict=True):
                    if (
                        kind == "additional_content.ide_context"
                        and part.type == "input_text"
                        and part.text
                    ):
                        self.ide_context = part.text
                prompt = item.prompt()
                text = prompt.text
                attachments = prompt.attachments
                inline_paths = prompt.inline_paths
            case _:
                return None
        if not text and not attachments and not local_images:
            return None
        for index, (source, previous, position) in enumerate(self.unpaired_prompts):
            if source != line.type and previous == text:
                self.unpaired_prompts.pop(index)
                if self.pending_image_prompt is not None and position == len(
                    self.messages
                ):
                    self.pending_image_prompt = None
                    break
                identity = context_item_id(line.payload)
                if identity is not None and position < len(self.messages):
                    self.messages[position].metadata = {
                        **(self.messages[position].metadata or {}),
                        "native_item_ids": [identity],
                    }
                self.ide_context = None
                return None
        else:
            position = len(self.messages) + int(self.pending_image_prompt is not None)
            self.unpaired_prompts.append((line.type, text, position))
        context, self.ide_context = self.ide_context, None
        return prompt_content(
            text,
            ide_context=context,
            inline_paths=inline_paths,
            local_images=local_images,
        ), attachments


@dataclass(frozen=True)
class SubagentCall:
    """One `sub_agent_activity` line of the parent rollout.

    The parent turn and tool call that started or prompted a child thread, and
    when, so the child's runs can be linked back to it.
    """

    parent_run_id: str
    parent_tool_call_id: str
    occurred_at_ms: int


@dataclass
class SubagentTail:
    """One child thread's rollout within a session's tail.

    Its own cursor, conversation, and open turn, plus the parent calls already
    linked to its committed runs.
    """

    thread_id: str
    path: Path
    name: str = ""  # Final component of the runtime's agent path.
    cwd: str = ""  # from the child rollout's own session metadata
    offset: int = 0
    conversation: Conversation | None = None
    recorded: set[str] = field(default_factory=set)
    existing_run_ids: set[str] = field(default_factory=set)
    open_turn: OpenTurn | None = None
    own_turns_started: bool = False
    last_item_id: str | None = None
    compactions_pending: bool = False
    message_identities: UserMessageIdentities = field(
        default_factory=UserMessageIdentities
    )
    linked_call_ids: set[str] = field(default_factory=set)


@dataclass
class TailState(TranscriptState):
    """One streamed session. Its rollout lives on the client machine that streams it
    (`octomate codex tail`); the stream route feeds `feed_remote`, which drives the
    per-line assembly. `transcript_path` is the client's claim in the client's own
    namespace, a label never opened here, and the subagent tails' paths are likewise
    the client's labels for its sibling files."""

    thread_id: str | None = None
    cwd: str = ""  # from the rollout's session metadata
    source: str | None = None
    existing_run_ids: set[str] = field(default_factory=set)
    open_turn: OpenTurn | None = None
    last_item_id: str | None = None
    compactions_pending: bool = False
    message_identities: UserMessageIdentities = field(
        default_factory=UserMessageIdentities
    )
    subagents: dict[str, SubagentTail] = field(default_factory=dict)
    subagent_calls: dict[str, list[SubagentCall]] = field(default_factory=dict)
    classified_rollouts: set[Path] = field(default_factory=set)
    # Stop requests a drain after this turn's terminal transcript line commits.
    drain_turn: str | None = None


class CodexTranscriptTailer:
    """Assembles Codex turns from rollout lines streamed in by `octomate codex tail`.

    The stream is the only assembler — the server never opens a rollout file, even
    for a session on this machine. Hooks establish sessions; only the rollout
    writes runs, prompts, response items, tool activity, reasoning and usage.
    Each connection yields run brackets and whole-item events for its native
    address. Committed and driven turns stay silent; replay of an open turn starts
    a fresh fold. The end is published only after the run and ledger are durable. Codex
    documents `transcript_path` for hook convenience while warning that its format
    is unstable, so parsing is deliberately narrow and fail-forward.

    A parser update does not repair completed imports. To repair a session, stop
    its tail and verify the full procedure on a consistent database copy first:
    identify only its external runs missing prompts, load those `ExternalAgentRun`
    schemas through Arcanus, clear their `end_offset`, and commit. Re-stream the
    complete original rollout with the same session id and verified sender.
    `record_external_run` replaces the incomplete model history in transcript
    order; `bind_native_run` reuses each existing reply's ledger row by turn id.
    Compare run ids, reply ledger ids, prompt timestamps and bindings before and
    after, and replay again to check idempotency. Model message ids are replaced,
    so inspect shared histories and artifact bindings before selecting any turn.
    Never clear offsets automatically or change a live database without approval.
    """

    agent_tentacle_id: str

    def __init__(
        self,
        *,
        agent_tentacle_id: str,
        conversations: ConversationManager,
        files: FileManager,
        threads: ThreadManager,
        users: UserManager,
        locks: SessionLocks | None = None,
    ) -> None:
        self.agent_tentacle_id = agent_tentacle_id
        self.conversation_manager = conversations
        self.files: FileManager = files
        self.thread_manager = threads
        self.users = users
        self.locks = locks if locks is not None else SessionLocks()
        self.sessions: dict[str, TailState] = {}

    async def stop_turn(self, session_id: str, turn_id: str | None) -> None:
        """Request a drain after this turn's terminal line, without holding Stop.

        Codex may flush the reply and `task_complete` only after its hook returns.
        A timeout must not finalize the stream before those bytes arrive. An open
        turn stays attached until its matching terminal line commits; a turn already
        finished can drain immediately. Without a turn id, the idle limit owns exit.
        """
        state = self.sessions.get(session_id)
        if state is None or turn_id is None:
            return
        state.drain_turn = turn_id
        run_id = self.turn_run_id(session_id, turn_id, state.existing_run_ids)
        if run_id in state.recorded and (
            state.open_turn is None or state.open_turn.turn_id != turn_id
        ):
            state.stop_event.set()

    @staticmethod
    def turn_run_id(session_id: str, turn_id: str, existing_ids: set[str]) -> str:
        """Scope new Codex runs by session so forked rollouts never collide on PK."""
        if turn_id in existing_ids:
            return turn_id
        return f"{session_id}:{turn_id}"

    async def shutdown(self) -> None:
        self.sessions.clear()

    async def attach_remote(
        self,
        session_id: str,
        transcript_path: Path,
        sender: UserProfile,
        address: ChannelAddress,
        impulses: ObjectSendStream[Impulse],
    ) -> tuple[TailState, dict[UUID7, int]]:
        """Register a streamed session — its rollout lives on the client machine
        that streams it (`octomate codex tail`) — and answer where its files resume.

        The answer is always byte 0: a rollout's head is load-bearing (`session_meta`
        carries the thread id every child classification checks against, and the
        parent's `sub_agent_activity` lines are what link child runs to their spawning
        calls), so a reconnect re-streams whole files and the committed-turn guard
        skips what is already durable. Child files are not named here either: the
        client registers each file by its opening `session_meta` and receives
        its conversation UUID.

        A lingering registration (its client died without a close) is replaced; the
        dead route feeds the state object it attached, and its commits are
        idempotent.
        """
        state = TailState(
            session_id, transcript_path, asyncio.Event(), sender, address, impulses
        )
        state.conversation = await self.ensure_session(session_id)
        state.recorded = state.conversation.native_run_ids
        state.existing_run_ids = {
            run.id
            for run in state.conversation.runs
            if isinstance(run, ExternalAgentRun)
        }
        self.sessions[session_id] = state
        logger.info("session %s: remote tail attached", session_id)
        return state, {state.conversation.id: 0}

    async def feed_remote(
        self,
        state: TailState,
        key: str | None,
        raw: str,
        start: int,
        end: int,
        *,
        visualizations: list[HtmlSnapshot] | None = None,
    ) -> AsyncGenerator[ReactStreamEvent[str]]:
        """Yield agent events decoded from one uploaded transcript record,
        against offsets the client measured in its own file. Takes the state rather
        than a session id so a superseded connection keeps feeding the state it
        attached, never whoever registered after it. `key` is None for the session's
        own rollout, else the client's label for a sibling file."""
        if key is None:
            state.offset = end
            try:
                line = rollout_line_adapter.validate_json(raw)
            except ValidationError:
                logger.debug("skipping unmodeled Codex rollout line")
                line = None
            async with aclosing(
                self.process_line(
                    state, line, start, end, visualizations=visualizations
                )
            ) as events:
                async for event in events:
                    yield event
            if not state.once and state.catchup_end and end >= state.catchup_end:
                state.catchup_end = 0
                if state.open_turn is not None and state.open_turn.native is not None:
                    yield RunActivityChangedEvent(activity="working")
            return
        tail = await self.remote_subagent(state, key, raw)
        if tail is None:
            return
        tail.offset = end
        try:
            line = rollout_line_adapter.validate_json(raw)
        except ValidationError:
            logger.debug(
                "skipping unmodeled Codex subagent line in session %s/%s",
                state.session_id,
                tail.thread_id,
            )
            return
        await self.process_subagent_line(state, tail, line, start, end)

    async def remote_subagent(
        self, state: TailState, key: str, raw: str
    ) -> SubagentTail | None:
        """The child tail a client label maps to, classified on first sight from the
        line in hand — `discover_subagent`'s test without the disk read it cannot do
        here. The first line is the file's `session_meta`, because every remote file
        streams from byte 0; a label that names no child of this session is
        remembered and its lines dropped."""
        path = Path(key)
        for tail in state.subagents.values():
            if tail.path == path:
                return tail
        if path in state.classified_rollouts:
            return None
        if state.thread_id is None:
            return None
        try:
            line = rollout_line_adapter.validate_json(raw)
            if line.type != "session_meta":
                return None
            metadata = session_metadata_adapter.validate_python(line.payload)
        except ValidationError:
            logger.debug("skipping remote rollout with malformed metadata: %s", key)
            return None
        state.classified_rollouts.add(path)
        tail = self.subagent_from_metadata(state, metadata, path)
        if tail is None:
            return None
        await self.prepare_subagent(state, tail)
        return tail

    def detach_remote(self, state: TailState) -> None:
        """Drop a remote session's registration. Nothing commits on the way out, eof
        or not — a Codex turn closes on its own `task_complete`/`turn_aborted` line,
        so a turn still open here is mid-flight, and committing it would plant its id
        in the committed-turn guard where the completed version could never replace
        it. The next connect re-streams from byte 0 and the closed turn lands whole."""
        if self.sessions.get(state.session_id) is state:
            del self.sessions[state.session_id]

    async def ensure_session(self, session_id: str) -> Conversation:
        thread = await self.thread_manager.ensure(
            ThreadKey(
                channel_tentacle_id=self.agent_tentacle_id,
                chat_type="thread",
                chat_id=session_id,
            ),
            native=True,
        )
        return await self.conversation_manager.ensure(
            thread.id,
            agent_tentacle_id=self.agent_tentacle_id,
            native=True,
            with_run_messages=False,
        )

    async def process_line(
        self,
        state: TailState,
        line: RolloutLine | None,
        start: int,
        end: int,
        *,
        visualizations: list[HtmlSnapshot] | None = None,
    ) -> AsyncGenerator[ReactStreamEvent[str]]:
        if line is None:
            return
        state.message_identities.consume(line, state.session_id)
        if line.type == "response_item" and not is_injected_message(line.payload):
            state.last_item_id = context_item_id(line.payload)
        turn = state.open_turn
        prompt = None
        if turn is not None and turn.native is not None:
            prompt = turn.consume_prompt(line)
            if (pending := turn.pending_image_prompt) is not None:
                turn.pending_image_prompt = None
                event = await turn.native.prompt(
                    message_id=pending.message_id,
                    text=pending.text,
                    timestamp=pending.timestamp,
                    metadata={**codex_metadata(), "native_item_ids": []},
                )
                if event is not None:
                    yield event
        match line.type:
            case "compacted":
                await self.record_compaction(state, line, start, end)
                return
            case "session_meta":
                try:
                    metadata = session_metadata_adapter.validate_python(line.payload)
                except ValidationError:
                    logger.debug("skipping malformed Codex session metadata")
                    return
                state.thread_id = metadata.id or state.thread_id or state.session_id
                state.cwd = metadata.cwd
                state.source = metadata.originator or (
                    metadata.source if isinstance(metadata.source, str) else None
                )
                return
            case "event_msg" if payload_type(line) == "task_started":
                turn_id = line.payload.get("turn_id")
                if not isinstance(turn_id, str) or not turn_id:
                    return
                if state.open_turn is not None:
                    for event in await self.close_turn(state):
                        yield event
                run_id = self.turn_run_id(
                    state.session_id, turn_id, state.existing_run_ids
                )
                state.open_turn = OpenTurn(
                    turn_id=turn_id,
                    run_id=run_id,
                    start_offset=start,
                    end_offset=end,
                    timestamp=line.timestamp,
                    source=state.source,
                    checklist=NativeChecklist(state.conversation.id)
                    if state.conversation
                    else None,
                )
                state.open_turn.native = await NativeRun.open(
                    run_id=run_id,
                    native_turn_id=turn_id,
                    state=state,
                    conversations=self.conversation_manager,
                    files=self.files,
                    threads=self.thread_manager,
                    users=self.users,
                    locks=self.locks,
                    messages=state.open_turn.messages,
                )
                if state.open_turn.native is not None:
                    yield RunStartedEvent(
                        address=state.address,
                        sender=state.sender,
                        external=True,
                    )
                return
        kind = payload_type(line)
        if turn is None:
            return
        turn.end_offset = end
        if line.type == "event_msg" and kind == "item_completed":
            await self.identify_compaction(state, turn, line)
        if line.type == "turn_context":
            self.consume_turn_context(turn, line)
            return
        if turn.native is not None and prompt is not None:
            text, attachments = prompt
            message_id = (
                turn.turn_id if not turn.native.prompts else f"{turn.turn_id}:{start}"
            )
            if (
                line.type == "event_msg"
                and line.payload.get("local_images")
                and not attachments
            ):
                turn.pending_image_prompt = PendingImagePrompt(
                    message_id=message_id, timestamp=line.timestamp, text=text
                )
                return
            event = await turn.native.prompt(
                message_id=message_id,
                text=text,
                attachments=attachments,
                timestamp=line.timestamp,
                metadata={
                    **codex_metadata(),
                    "native_item_ids": [context_item_id(line.payload)]
                    if context_item_id(line.payload)
                    else [],
                },
            )
            if event is not None:
                yield event
            return
        if line.type == "response_item" and turn.native is not None:
            turn.has_response_items = True
            if visualizations:
                limits = self.files.config
                if len(visualizations) > limits.max_files_per_message:
                    visualizations = None
                else:
                    visualizations = [
                        snapshot
                        for snapshot in visualizations
                        if len(snapshot.html.encode("utf-8")) <= limits.max_file_size
                    ]
            if visualizations:
                if state.sender.user_id is None:
                    raise ValueError(
                        "HTML capture requires a registered artifact owner"
                    )
                turn.visualizations[len(turn.messages)] = visualizations
            for event in self.consume_response_item(
                turn, line, captured=bool(visualizations)
            ):
                yield event
            return
        if line.type != "event_msg":
            return
        match kind:
            case "item_completed" if turn.native is not None:
                match line.payload:
                    case {
                        "thread_id": session_id,
                        "turn_id": turn_id,
                        "item": {
                            "type": "McpToolCall",
                            "server": "octomate",
                            "id": str() as call_id,
                            "result": {"_meta": dict() as meta},
                        },
                    } if session_id == state.session_id and turn_id == turn.turn_id:
                        turn.native.observe_app(call_id, meta)
                for event in self.consume_completed_command(turn, line):
                    yield event
            case "mcp_tool_call_end" if turn.native is not None:
                match line.payload:
                    case {
                        "turn_id": turn.turn_id,
                        "call_id": str() as call_id,
                        "invocation": {"server": "octomate"},
                        "result": {"Ok": {"_meta": dict() as meta}},
                    }:
                        turn.native.observe_app(call_id, meta)
            case "token_count":
                turn.usage = self.parse_usage(line.payload)
            case "sub_agent_activity":
                child_thread_id = line.payload.get("agent_thread_id")
                tool_call_id = line.payload.get("event_id")
                occurred_at_ms = line.payload.get("occurred_at_ms")
                activity_kind = line.payload.get("kind")
                if (
                    isinstance(child_thread_id, str)
                    and isinstance(tool_call_id, str)
                    and isinstance(occurred_at_ms, int)
                    and activity_kind in {"started", "interacted"}
                ):
                    state.subagent_calls.setdefault(child_thread_id, []).append(
                        SubagentCall(
                            turn.run_id or turn.turn_id, tool_call_id, occurred_at_ms
                        )
                    )
            case "task_complete" | "turn_aborted":
                ended_id = line.payload.get("turn_id")
                if ended_id == turn.turn_id:
                    # An aborted turn is still real work in the file — commit what it
                    # reached, as an interrupted Claude turn commits at the next
                    # prompt. (`turn_aborted` carries no last message; the fallback
                    # read is a no-op there.)
                    fallback = line.payload.get("last_agent_message")
                    if not turn.answer and isinstance(fallback, str):
                        turn.answer = answer_part(
                            visualization_text(fallback, final=True)[0]
                            if turn.visualizations
                            else fallback
                        ).content
                    for event in await self.close_turn(
                        state, interrupted=kind == "turn_aborted"
                    ):
                        yield event
                    # An interrupt can skip Stop. Release the tail before the next
                    # prompt opens an edited rollout under the same session lock.
                    if ended_id == state.drain_turn or (
                        kind == "turn_aborted" and end > state.catchup_end
                    ):
                        state.stop_event.set()

    def subagent_from_metadata(
        self, state: TailState, metadata: SessionMetadata, path: Path
    ) -> SubagentTail | None:
        """A new child tail when the metadata names a thread-spawned child of this
        session — the test `remote_subagent` runs against a file's streamed opening
        line."""
        source = metadata.source
        spawn = (
            source.subagent.thread_spawn
            if source is not None
            and not isinstance(source, str)
            and source.subagent is not None
            else None
        )
        if (
            spawn is None
            or metadata.session_id != state.session_id
            or spawn.parent_thread_id != state.thread_id
            or not metadata.id
            or self.uuid7_timestamp(metadata.id) is None
        ):
            return None
        tail = SubagentTail(
            thread_id=metadata.id,
            path=path,
            cwd=metadata.cwd,
            name=spawn.agent_path.rsplit("/", 1)[-1],
        )
        state.subagents[tail.thread_id] = tail
        return tail

    async def prepare_subagent(self, state: TailState, tail: SubagentTail) -> None:
        """The child's durable state: its conversation under the parent's, and the
        committed-turn guard seeded from what is already assembled."""
        parent = state.conversation
        assert parent is not None
        tail.conversation = await self.conversation_manager.ensure(
            parent.thread_id,
            agent_tentacle_id=self.agent_tentacle_id,
            native=True,
            with_run_messages=False,
            subagent_id=tail.thread_id,
            name=tail.name,
            parent_conversation_id=parent.id,
        )
        tail.recorded = tail.conversation.native_run_ids
        tail.existing_run_ids = {
            run.id
            for run in tail.conversation.runs
            if isinstance(run, ExternalAgentRun)
        }
        tail.linked_call_ids = {
            run.parent_tool_call_id
            for run in tail.conversation.runs
            if run.parent_tool_call_id is not None
        }

    async def process_subagent_line(
        self,
        state: TailState,
        tail: SubagentTail,
        line: RolloutLine,
        start: int,
        end: int,
    ) -> None:
        tail.message_identities.consume(line, tail.thread_id)
        if line.type == "response_item" and not is_injected_message(line.payload):
            tail.last_item_id = context_item_id(line.payload)
        match line.type:
            case "compacted":
                if tail.own_turns_started:
                    await self.record_compaction(state, line, start, end, tail=tail)
                return
            case "event_msg" if payload_type(line) == "task_started":
                turn_id = line.payload.get("turn_id")
                if not isinstance(turn_id, str) or not turn_id:
                    return
                if not tail.own_turns_started:
                    if not self.turn_belongs_to_subagent(tail.thread_id, turn_id):
                        return
                    tail.own_turns_started = True
                await self.close_subagent_turn(state, tail)
                run_id = self.turn_run_id(
                    tail.thread_id, turn_id, tail.existing_run_ids
                )
                if tail.conversation is not None and run_id not in tail.recorded:
                    if state.replay:
                        state.replay_dirty = True
                    else:
                        self.thread_manager.publish_subagent(
                            state.sender.user_id, tail.conversation
                        )
                tail.open_turn = OpenTurn(
                    turn_id=turn_id,
                    run_id=run_id,
                    start_offset=start,
                    end_offset=end,
                    timestamp=line.timestamp,
                    source="subagent",
                    checklist=NativeChecklist(tail.conversation.id)
                    if tail.conversation
                    else None,
                )
                return
        kind = payload_type(line)
        turn = tail.open_turn
        if turn is not None and line.type == "event_msg" and kind == "item_completed":
            await self.identify_compaction(state, turn, line, tail=tail)
        if turn is None or (turn.run_id or turn.turn_id) in tail.recorded:
            return
        turn.end_offset = end
        if line.type == "turn_context":
            self.consume_turn_context(turn, line)
            return
        if (prompt := turn.consume_prompt(line)) is not None:
            content, _ = prompt
            turn.messages.append(
                ModelRequest(
                    parts=[
                        UserPromptPart(
                            content=[content]
                            if isinstance(content, TextContent)
                            else content,
                            timestamp=line.timestamp,
                        )
                    ],
                    timestamp=line.timestamp,
                    metadata={
                        **codex_metadata(),
                        "native_item_ids": [context_item_id(line.payload)]
                        if context_item_id(line.payload)
                        else [],
                    },
                )
            )
            return
        if line.type == "response_item":
            turn.has_response_items = True
            for _ in self.consume_response_item(turn, line):
                pass
            return
        if line.type != "event_msg":
            return
        match kind:
            case "item_completed":
                for _ in self.consume_completed_command(turn, line):
                    pass
            case "token_count":
                turn.usage = self.parse_usage(line.payload)
            case "task_complete" | "turn_aborted":
                ended_id = line.payload.get("turn_id")
                if ended_id == turn.turn_id:
                    fallback = line.payload.get("last_agent_message")
                    if not turn.answer and isinstance(fallback, str):
                        turn.answer = answer_part(fallback).content
                    await self.close_subagent_turn(
                        state, tail, aborted=kind == "turn_aborted"
                    )

    async def record_compaction(
        self,
        state: TailState,
        line: RolloutLine,
        start: int,
        end: int,
        *,
        tail: SubagentTail | None = None,
        native_compaction_id: str | None = None,
        last_item_id: str | None = None,
    ) -> None:
        """Capture summary/checkpoint content without changing the archived turn."""
        try:
            item = CompactedItem.model_validate(line.payload)
            before = (
                last_item_id
                if native_compaction_id is not None
                else (tail or state).last_item_id
            )
            messages = item.to_messages(
                line.timestamp,
                last_item_id=before,
                item_aliases=(tail or state).message_identities.aliases,
            )
        except ValidationError:
            logger.debug("skipping malformed Codex compaction")
            return
        conversation = tail.conversation if tail is not None else state.conversation
        assert conversation is not None
        # TODO: Preserve the native compaction trigger when Codex exposes a reliable manual/auto signal.
        await self.conversation_manager.record_external_compaction(
            conversation,
            native_session_id=tail.thread_id if tail is not None else state.session_id,
            native_compaction_id=native_compaction_id,
            source=str(tail.path if tail is not None else state.transcript_path),
            start_offset=start,
            end_offset=end,
            happened_at=line.timestamp,
            messages=messages,
        )
        (tail or state).compactions_pending = True
        if native_compaction_id is None and messages:
            context = NativeMessage.model_validate(
                messages[0].metadata or {}
            ).compaction_context
            (tail or state).last_item_id = (
                context.replacement_ids[-1]
                if context is not None and context.replacement_ids
                else None
            )
        turn = tail.open_turn if tail is not None else state.open_turn
        replaying = state.offset < state.catchup_end
        if turn is None and not replaying:
            await self.conversation_manager.record_native_memberships(
                conversation,
                tail.thread_id if tail else state.session_id,
            )
            (tail or state).compactions_pending = False
        if turn is not None:
            turn.compacted = True
            if native_compaction_id is None:
                turn.compaction = PendingCompaction(line, start, end, before)

    async def identify_compaction(
        self,
        state: TailState,
        turn: OpenTurn,
        line: RolloutLine,
        *,
        tail: SubagentTail | None = None,
    ) -> None:
        """Bind the following completion ID to the already durable replacement."""
        pending = turn.compaction
        if pending is None:
            return
        try:
            event = CompactionCompletedEvent.model_validate(line.payload)
        except ValidationError:
            return
        session_id = tail.thread_id if tail is not None else state.session_id
        if event.thread_id != session_id or event.turn_id != turn.turn_id:
            return
        await self.record_compaction(
            state,
            pending.line,
            pending.start,
            pending.end,
            tail=tail,
            native_compaction_id=event.item.id,
            last_item_id=pending.last_item_id,
        )
        turn.compaction = None

    async def close_subagent_turn(
        self, state: TailState, tail: SubagentTail, *, aborted: bool = False
    ) -> None:
        turn = tail.open_turn
        tail.open_turn = None
        if turn is None:
            return
        run_id = turn.run_id or turn.turn_id
        if run_id in tail.recorded:
            return
        conversation = tail.conversation
        if conversation is None:
            raise RuntimeError(f"subagent {tail.thread_id} has no conversation")
        if not turn.messages:
            if state.replay:
                state.replay_dirty = True
            else:
                self.thread_manager.publish_subagent(
                    state.sender.user_id, conversation, status="cancelled"
                )
            return
        for message in reversed(turn.messages):
            if isinstance(message, ModelResponse):
                if turn.usage is not None:
                    message.usage = turn.usage
                break
        with codex_logfire.span(
            "codex.tailer.commit_subagent_turn {turn_id} [{session_id}]",
            turn_id=turn.turn_id,
            session_id=state.session_id,
            child_thread_id=tail.thread_id,
            start_offset=turn.start_offset,
            end_offset=turn.end_offset,
            messages=len(turn.messages),
        ) as span:
            async with self.locks.hold(
                state.session_id, acquire_timeout=COMMIT_LOCK_TIMEOUT
            ):
                call = next(
                    (
                        candidate
                        for candidate in reversed(
                            state.subagent_calls.get(tail.thread_id, [])
                        )
                        if candidate.occurred_at_ms
                        <= int(turn.timestamp.timestamp() * 1000)
                        and candidate.parent_tool_call_id not in tail.linked_call_ids
                    ),
                    None,
                )
                run = await self.conversation_manager.record_external_run(
                    conversation,
                    run_id=run_id,
                    native_turn_id=turn.turn_id,
                    messages=turn.messages,
                    name=self.agent_tentacle_id,
                    model_name=turn.model_name,
                    context_used=turn.usage.input_tokens
                    if turn.usage is not None
                    else None,
                    context_window=turn.usage.details.get("model_context_window")
                    if turn.usage is not None
                    else None,
                    permission_mode=turn.permission_mode,
                    cwd=Path(tail.cwd) if tail.cwd else None,
                    native_session_id=tail.thread_id,
                    source=turn.source,
                    start_offset=turn.start_offset,
                    end_offset=turn.end_offset,
                    parent_run_id=call.parent_run_id if call is not None else None,
                    parent_tool_call_id=call.parent_tool_call_id
                    if call is not None
                    else None,
                )
                span.set_attribute("committed", run is not None)
                if run is None:
                    return
                tail.recorded.add(run_id)
                if state.replay:
                    state.replay_dirty = True
                else:
                    self.thread_manager.publish_subagent(
                        state.sender.user_id,
                        conversation,
                        status="cancelled" if aborted else "completed",
                    )
                if tail.compactions_pending and state.offset >= state.catchup_end:
                    await self.conversation_manager.record_native_memberships(
                        conversation, tail.thread_id
                    )
                    tail.compactions_pending = False
                if call is not None:
                    tail.linked_call_ids.add(call.parent_tool_call_id)
                logger.info(
                    "session %s: subagent %s turn %s synced — %d messages, bytes %d-%d",
                    state.session_id,
                    tail.thread_id,
                    turn.turn_id,
                    len(turn.messages),
                    turn.start_offset,
                    turn.end_offset,
                )

    async def flush_compactions(self, state: TailState) -> None:
        """Resolve any pending native compactions once catch-up streaming ends."""
        if state.compactions_pending and state.conversation is not None:
            await self.conversation_manager.record_native_memberships(
                state.conversation, state.session_id
            )
            state.compactions_pending = False
        for tail in state.subagents.values():
            if tail.compactions_pending and tail.conversation is not None:
                await self.conversation_manager.record_native_memberships(
                    tail.conversation, tail.thread_id
                )
                tail.compactions_pending = False

    async def close_turn(
        self, state: TailState, *, interrupted: bool = False
    ) -> list[ReactStreamEvent[str]]:
        turn = state.open_turn
        state.open_turn = None
        replaying = state.offset < state.catchup_end
        if turn is None or turn.native is None:
            if (
                state.compactions_pending
                and state.conversation is not None
                and not replaying
            ):
                await self.conversation_manager.record_native_memberships(
                    state.conversation, state.session_id
                )
                state.compactions_pending = False
            return []
        for message in reversed(turn.messages):
            if isinstance(message, ModelResponse):
                if turn.usage is not None:
                    message.usage = turn.usage
                break
        conversation = state.conversation
        assert conversation is not None
        if (
            turn.compacted
            and not turn.messages
            and not turn.answer
            and not turn.has_response_items
        ):
            if state.compactions_pending and not replaying:
                await self.conversation_manager.record_native_memberships(
                    conversation, state.session_id
                )
                state.compactions_pending = False
            state.recorded.add(turn.run_id or turn.turn_id)
            return [
                RunEndedEvent(
                    external=True,
                    outcome="cancelled" if interrupted else "completed",
                )
            ]
        events: list[ReactStreamEvent[str]] = []
        run_id = turn.run_id or turn.turn_id
        with codex_logfire.span(
            "codex.tailer.commit_turn {turn_id} [{session_id}]",
            turn_id=turn.turn_id,
            session_id=state.session_id,
            start_offset=turn.start_offset,
            end_offset=turn.end_offset,
            messages=len(turn.messages),
        ) as span:
            async with self.locks.hold(
                state.session_id, acquire_timeout=COMMIT_LOCK_TIMEOUT
            ):
                run = await self.conversation_manager.record_external_run(
                    conversation,
                    run_id=run_id,
                    native_turn_id=turn.turn_id,
                    messages=turn.messages,
                    name=self.agent_tentacle_id,
                    model_name=turn.model_name,
                    context_used=turn.usage.input_tokens
                    if turn.usage is not None
                    else None,
                    context_window=turn.usage.details.get("model_context_window")
                    if turn.usage is not None
                    else None,
                    permission_mode=turn.permission_mode,
                    cwd=Path(state.cwd) if state.cwd else None,
                    native_session_id=state.session_id,
                    source=turn.source,
                    start_offset=turn.start_offset,
                    end_offset=turn.end_offset,
                )
                span.set_attribute("committed", run is not None)
                if run is not None:
                    events.extend(await self.capture_html(state, turn, run))
                if state.compactions_pending and not replaying:
                    await self.conversation_manager.record_native_memberships(
                        conversation, state.session_id
                    )
                    state.compactions_pending = False
                events.extend(
                    await turn.native.close(
                        run,
                        result=turn.build_result(str(conversation.id)),
                        outcome="cancelled" if interrupted else "completed",
                    )
                )
                logger.info(
                    "session %s: turn %s synced — %d messages, bytes %d-%d",
                    state.session_id,
                    turn.turn_id,
                    len(turn.messages),
                    turn.start_offset,
                    turn.end_offset,
                )
        return events

    async def capture_html(
        self, state: TailState, turn: OpenTurn, run: ExternalAgentRun
    ) -> list[ArtifactAvailableEvent]:
        """Persist client snapshots and bind them to the completed native response.

        The bearer supplies ownership; client paths are labels only. Artifacts use
        the existing file storage, ledger and event stream before the run closes.
        """
        if not turn.visualizations:
            return []
        owner_id = state.sender.user_id
        conversation = state.conversation
        assert owner_id is not None
        assert turn.native is not None
        assert conversation is not None
        events: list[ArtifactAvailableEvent] = []
        for position, snapshots in turn.visualizations.items():
            async for reference, stored in self.files.store_native_html(
                snapshots, owner_id=owner_id
            ):
                quiet = state.replay
                message = await self.thread_manager.record_artifact(
                    conversation.thread_id,
                    HtmlArtifact(
                        owner_id=owner_id,
                        title=reference.title or reference.path.stem,
                        mode=reference.mode,
                        file_id=stored.id,
                    ),
                    sender=state.sender,
                    agent_tentacle_id=self.agent_tentacle_id,
                    happened_at=run.messages[position].timestamp,
                    quiet=quiet,
                    historical=True,
                )
                if quiet:
                    state.replay_dirty = True
                await self.thread_manager.bind_messages(
                    [message.id],
                    run.messages[position].id,
                    kind="assistant_reply",
                    run_id=run.id,
                )
                events.append(
                    ArtifactAvailableEvent(
                        message_id=message.id, artifact_id=message.artifact_id
                    )
                )
        return events

    @staticmethod
    def turn_belongs_to_subagent(thread_id: str, turn_id: str) -> bool:
        thread_time = CodexTranscriptTailer.uuid7_timestamp(thread_id)
        turn_time = CodexTranscriptTailer.uuid7_timestamp(turn_id)
        return (
            thread_time is not None
            and turn_time is not None
            and turn_time >= thread_time
        )

    @staticmethod
    def uuid7_timestamp(value: str) -> int | None:
        try:
            parsed = UUID(value)
        except ValueError:
            return None
        if parsed.version != 7:
            return None
        return parsed.timestamp

    @staticmethod
    def parse_usage(payload: JsonObject) -> RequestUsage | None:
        info = payload.get("info")
        if not isinstance(info, dict):
            return None
        usage = info.get("last_token_usage")
        if not isinstance(usage, dict):
            return None
        values = {key: value for key, value in usage.items() if isinstance(value, int)}
        details = {"reasoning_output_tokens": values.get("reasoning_output_tokens", 0)}
        window = info.get("model_context_window")
        if isinstance(window, int) and not isinstance(window, bool) and window > 0:
            details["model_context_window"] = window
        return RequestUsage(
            input_tokens=values.get("input_tokens", 0),
            output_tokens=values.get("output_tokens", 0),
            cache_read_tokens=values.get("cached_input_tokens", 0),
            details=details,
        )

    @staticmethod
    def consume_turn_context(turn: OpenTurn, line: RolloutLine) -> None:
        model = line.payload.get("model")
        turn.model_name = model if isinstance(model, str) else None
        try:
            turn.permission_mode = TurnPermissions.model_validate(
                line.payload
            ).permission_mode
        except ValueError as error:
            # Custom native permissions are valid history, but not a forkable preset.
            turn.permission_mode = None
            reason = str(error)
            if isinstance(error, ValidationError):
                reason = "; ".join(
                    f"{'.'.join(map(str, detail['loc']))}: {detail['msg']}"
                    for detail in error.errors(
                        include_input=False, include_context=False, include_url=False
                    )
                )
            logger.debug(
                "Codex turn %s has no matching permission preset; "
                "history sync continues, but forking is unavailable: %s",
                turn.turn_id,
                reason,
            )

    @staticmethod
    def consume_completed_command(
        turn: OpenTurn, line: RolloutLine
    ) -> Iterator[AgentStreamEvent]:
        payload = line.payload.get("item")
        if not isinstance(payload, dict) or payload.get("type") != "CommandExecution":
            return
        item = CompletedCommandItem.model_validate(payload)
        if item.id in turn.pending_calls or any(
            isinstance(part, NativeToolCallPart) and part.tool_call_id == item.id
            for message in turn.messages
            for part in message.parts
        ):
            return
        call = NativeToolCallPart(
            tool_name="codex_command_execution",
            tool_call_id=item.id,
            args={
                "command": shlex.join(item.command),
                "cwd": item.cwd,
                "status": item.status,
                "commandActions": [model_json(action) for action in item.parsed_cmd],
            },
            provider_name=CODEX_PROVIDER_NAME,
        )
        outcome = (
            "success"
            if item.status == "completed"
            else "denied"
            if item.status == "declined"
            else "failed"
        )
        result = NativeToolReturnPart(
            tool_name=call.tool_name,
            tool_call_id=item.id,
            content=item.aggregated_output,
            outcome=outcome,
            provider_name=CODEX_PROVIDER_NAME,
        )
        turn.messages.append(
            ModelResponse(
                parts=[call, result],
                timestamp=line.timestamp,
                provider_name=CODEX_PROVIDER_NAME,
                provider_response_id=item.id,
                metadata=codex_metadata(),
            )
        )
        yield FunctionToolCallEvent(
            part=ToolCallPart(
                tool_name=call.tool_name,
                tool_call_id=item.id,
                args=call.args,
                provider_name=CODEX_PROVIDER_NAME,
            )
        )
        yield FunctionToolResultEvent(
            part=ToolReturnPart(
                tool_name=call.tool_name,
                tool_call_id=item.id,
                content=result.content,
                outcome=outcome,
            )
        )

    @staticmethod
    def consume_response_item(
        turn: OpenTurn, line: RolloutLine, *, captured: bool = False
    ) -> Iterator[StreamEvents[str]]:
        """Yield whole items, hiding captured references without editing the rollout."""
        payload = line.payload
        kind = payload_type(line)
        match kind:
            case "message" if payload.get("role") == "assistant":
                texts: list[str] = []
                content = payload.get("content")
                if not isinstance(content, list):
                    return
                for part in content:
                    if isinstance(part, dict) and isinstance(
                        part_text := part.get("text"), str
                    ):
                        texts.append(part_text)
                text = "\n".join(texts)
                if text:
                    text = visualization_text(text, final=True)[0] if captured else text
                    response_id = payload.get("id")
                    part = answer_part(text)
                    turn.messages.append(
                        ModelResponse(
                            parts=[part],
                            timestamp=line.timestamp,
                            provider_name=CODEX_PROVIDER_NAME,
                            provider_response_id=response_id
                            if isinstance(response_id, str)
                            else None,
                            metadata={
                                **codex_metadata(),
                                "native_item_ids": [context_item_id(payload)]
                                if context_item_id(payload)
                                else [],
                            },
                        )
                    )
                    yield PartStartEvent(index=turn.part_index, part=part)
                    yield PartEndEvent(index=turn.part_index, part=part)
                    turn.part_index += 1
                    if (
                        payload.get("phase") == "final_answer"
                        or payload.get("phase") is None
                    ):
                        turn.answer = part.content
                return
            case "reasoning":
                parts: list[ThinkingPart] = []
                for field in ("content", "summary"):
                    blocks = payload.get(field)
                    if not isinstance(blocks, list):
                        continue
                    texts = [
                        fragment
                        for block in blocks
                        if isinstance(block, str | dict)
                        if isinstance(
                            fragment := block
                            if isinstance(block, str)
                            else block.get("text"),
                            str,
                        )
                    ]
                    content = "\n\n".join(texts)
                    if not content:
                        continue
                    parts.append(
                        ThinkingPart(
                            content=content,
                            provider_name=CODEX_PROVIDER_NAME,
                            provider_details={
                                "reasoning_format": "summary"
                                if field == "summary"
                                else "reasoning"
                            },
                        )
                    )
                encrypted = payload.get("encrypted_content")
                if not parts and isinstance(encrypted, str) and encrypted:
                    response_id = payload.get("id")
                    parts.append(
                        ThinkingPart(
                            content="",
                            id=response_id if isinstance(response_id, str) else None,
                            provider_name=CODEX_PROVIDER_NAME,
                        )
                    )
                for part in parts:
                    turn.messages.append(
                        ModelResponse(
                            parts=[part],
                            timestamp=line.timestamp,
                            provider_name=CODEX_PROVIDER_NAME,
                            metadata={
                                **codex_metadata(),
                                "native_item_ids": [context_item_id(payload)]
                                if context_item_id(payload)
                                else [],
                            },
                        )
                    )
                    yield PartStartEvent(index=turn.part_index, part=part)
                    yield PartEndEvent(index=turn.part_index, part=part)
                    turn.part_index += 1
                return
            case "custom_tool_call" | "function_call":
                call_id = payload.get("call_id")
                name = payload.get("name")
                if isinstance(call_id, str) and isinstance(name, str):
                    item_id = payload.get("id")
                    args = payload.get("input", payload.get("arguments", {}))
                    call = NativeToolCallPart(
                        tool_name=name,
                        id=item_id
                        if name == "exec" and isinstance(item_id, str)
                        else None,
                        args=args if isinstance(args, str | dict) else {},
                        tool_call_id=call_id,
                        provider_name=CODEX_PROVIDER_NAME,
                    )
                    turn.pending_calls[call_id] = call
                    yield FunctionToolCallEvent(
                        part=ToolCallPart(
                            tool_name=call.tool_name,
                            args=call.args,
                            tool_call_id=call_id,
                            provider_name=CODEX_PROVIDER_NAME,
                        )
                    )
                return
            case "custom_tool_call_output" | "function_call_output":
                call_id = payload.get("call_id")
                if not isinstance(call_id, str):
                    return
                call = turn.pending_calls.pop(call_id, None)
                if call is None:
                    return
                output = payload.get("output", "")
                yield FunctionToolResultEvent(
                    part=ToolReturnPart(
                        tool_name=call.tool_name,
                        content=output,
                        tool_call_id=call_id,
                    )
                )
                result = NativeToolReturnPart(
                    tool_name=call.tool_name,
                    content=output,
                    tool_call_id=call_id,
                    provider_name=CODEX_PROVIDER_NAME,
                )
                turn.messages.append(
                    ModelResponse(
                        parts=[call, result],
                        timestamp=line.timestamp,
                        provider_name=CODEX_PROVIDER_NAME,
                        provider_response_id=call_id,
                        metadata={
                            **codex_metadata(),
                            "native_item_ids": ["call:" + call_id, "return:" + call_id],
                        },
                    )
                )
                if (
                    call.tool_name != "update_plan"
                    or output != "Plan updated"
                    or turn.checklist is None
                ):
                    return
                try:
                    plan = (
                        recorded_plan_adapter.validate_json(call.args)
                        if isinstance(call.args, str)
                        else recorded_plan_adapter.validate_python(call.args)
                    )
                except ValidationError:
                    return
                yield from turn.checklist.replace(
                    tuple(
                        TodoEntry(content=item["step"], status=item["status"])
                        for item in plan["plan"]
                    )
                )
                turn.checklist.record(turn.messages[-1])
