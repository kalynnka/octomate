"""Assembly of native dsh turns from a streamed session log.

History entries streamed in by `octomate deepseek tail` feed `DeepseekEventTailer`,
which commits each completed turn as an `ExternalAgentRun`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import mimetypes
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from anyio.abc import ObjectSendStream
from octomate_protocol.deepseek import ImageRef, InlineMedia
from pydantic import UUID7, ValidationError
from pydantic_ai.messages import ModelMessage, TextContent

from octomate.events import RunActivityChangedEvent, RunStartedEvent
from octomate.managers.conversation import ConversationManager
from octomate.managers.files import FileManager
from octomate.managers.thread import ThreadManager
from octomate.managers.user import UserManager
from octomate.nerve import Impulse
from octomate.schemas.annotations import MessageAnnotations
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.files import InlineAttachment
from octomate.schemas.runs import ExternalAgentRun
from octomate.schemas.thread import (
    Thread,
    ThreadKey,
)
from octomate.schemas.user import UserProfile
from octomate.telemetry import deepseek_logfire
from octomate.tentacles.locks import SessionLocks
from octomate.tentacles.stream import ReactStreamEvent
from octomate.tentacles.tailer import NativeRun, TranscriptState
from octomate.types.json import JsonObject
from tentacles.deepseek.adapter import (
    DeepseekRunAccumulator,
    deepseek_metadata,
)
from tentacles.deepseek.compactions import DeepseekCompactions
from tentacles.deepseek.wire import (
    HistoryEntry,
    SessionEvent,
    SessionEventFrame,
    SessionTitle,
    TurnEndData,
    TurnEndReasonData,
    permission_preset_of,
    request_route_of,
    text_of,
    turn_end_of,
    user_message_of,
)

logger = logging.getLogger(__name__)

COMMIT_LOCK_TIMEOUT = 30.0

# A `Stop` hook fires at dsh's turn-stopping seam, *before* the turn's
# `turn/end` is emitted and flushed — so the settle waits for the streamed
# close to commit before asking the drain, detached from the hook (which has
# already returned; awaiting there would deadlock the seam against its own
# flush). Bounded: a turn that outlives the wait is left for the next connect.
STOP_SETTLE_TIMEOUT = 5.0


def committed_floor(conversation: Conversation) -> int:
    """The highest event seq any committed turn covers — the stream resumes at
    the seq after it."""
    return max(
        (
            run.end_offset
            for run in conversation.runs
            if isinstance(run, ExternalAgentRun) and run.end_offset is not None
        ),
        default=-1,
    )


def event_time(event: SessionEvent) -> datetime:
    """A session event's own clock — `time` is epoch milliseconds."""
    return datetime.fromtimestamp(event.time / 1000, tz=UTC)


def stamp(messages: list[ModelMessage], timestamp: datetime) -> None:
    """Date the messages an event produced by that event's own clock — the
    accumulator stamps `now`, which is wrong for a turn replayed off the log
    (`AgentRun.started_at` and ordering both read from these)."""
    for message in messages:
        message.timestamp = timestamp


@dataclass
class PendingPrompt:
    """One human `user/message` — the ledger row's raw material."""

    text: str | TextContent
    time: datetime
    seq: int
    via_gateway: bool
    metadata: JsonObject
    attachments: list[InlineAttachment[str | bytes]]


def human_prompt(
    event: SessionEvent, files: dict[str, bytes] | None, *, over_limit: bool
) -> PendingPrompt | None:
    """The human's own words in a `user/message`, or None. dsh logs injected
    user-role messages in the same turn — `agent-instructions`, `plugin`
    runtime context — which are the harness talking, not the ledger's prompt;
    human prompts and late question replies are the person's input."""
    message = user_message_of(event)
    if message is None or message.source.kind not in {"user", "user-question-reply"}:
        return None
    text = text_of(message.content)
    mentions = MessageAnnotations(raw=text, source="deepseek")
    attachments: list[InlineAttachment[str | bytes]] = []
    for index, ref in enumerate(event.prompt_attachments, 1):
        if over_limit:
            mentions.reference(
                ref.name or f"Attachment {index}",
                "Unimported attachment",
                note="Attachment count limit exceeded.",
            )
            continue
        if isinstance(ref, InlineMedia):
            data, media_type = ref.data, ref.media_type
        else:
            if files is None or ref.attachment_id not in files:
                mentions.reference(
                    ref.name or f"Attachment {index}", "Unimported attachment"
                )
                continue
            data = files[ref.attachment_id]
            if len(data) != ref.bytes:
                raise ValueError(
                    "DeepSeek attachment size does not match its reference"
                )
            media_type = (
                ref.media_type
                if isinstance(ref, ImageRef)
                else (mimetypes.guess_type(ref.name)[0] or "application/octet-stream")
            )
        file = InlineAttachment.from_content(
            data, media_type, name=ref.name, index=index
        )
        if file is not None:
            attachments.append(file)
    if not text and not attachments and not mentions.references:
        return None
    media = {
        i: {"data"}
        for i, block in enumerate(message.content)
        if block.type in ("image", "video", "audio", "file", "document")
    }
    payload = event.model_dump(mode="json", exclude={"data": {"content": media}})
    return PendingPrompt(
        text=TextContent(
            text, metadata={"annotations": mentions.model_dump(mode="json")}
        )
        if mentions.references
        else text,
        time=event_time(event),
        seq=event.seq,
        via_gateway=message.source.rpc_id is not None,
        metadata=deepseek_metadata([payload]),
        attachments=attachments,
    )


@dataclass
class OpenTurn:
    """The turn currently being assembled off the stream — its accumulator fed
    entry by entry, its seq range advancing to cover the last one folded in."""

    start_seq: int
    end_seq: int
    # The prompt arrived through the /api gateway (it carries the gateway's
    # rpcId) rather than being typed into a local CLI/TUI.
    prompt_via_gateway: bool
    permission_mode: str | None  # Observed permission preset for this turn.
    accumulator: DeepseekRunAccumulator = field(default_factory=DeepseekRunAccumulator)
    native: NativeRun | None = None


@dataclass
class TailState(TranscriptState):
    """One streamed session. Its log lives on the client machine that streams
    it (`octomate deepseek tail`, reading that machine's dsh gateway); the
    stream route feeds `feed_remote`, which drives the per-event assembly.
    `transcript_path` is the client's claim in the client's own namespace, a
    label never opened here."""

    cwd: str = field(kw_only=True)
    compactions: DeepseekCompactions | None = None
    floor: int = -1
    prompts: list[PendingPrompt] = field(default_factory=list)
    open_turn: OpenTurn | None = None
    context_window: int | None = None  # Latest request/context capacity across turns.
    # Pulses on every committed turn; a relayed `Stop` clears it and waits so
    # the finalize goes out only once the stopped turn is durable (or the
    # bounded wait ran out).
    commit_pulse: asyncio.Event = field(default_factory=asyncio.Event)


class DeepseekEventTailer:
    """Assembles native dsh turns from history entries streamed in by
    `octomate deepseek tail` — the stream is the only assembler: the server
    never opens a session log and never speaks to the client machine's dsh.

    The client reads its local gateway (`session.history`, which serves the
    zstd-framed log decoded and unpacked, cold sessions included) and ships
    each entry as one framed line, the event's dense `seq` standing where a
    file tail's byte offsets stand. Entries fold through the same
    `DeepseekRunAccumulator` the driven tentacle uses; a turn commits on its
    own `turn/end` line as an `ExternalAgentRun` keyed `<session>:<turn>`,
    carrying the seq range it was assembled from — the committed floor a
    reconnecting client is told to resume past. An open turn never commits at
    a connection boundary: the next connect re-streams it whole.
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
        self.files = files
        self.thread_manager = threads
        self.users = users
        self.locks = locks if locks is not None else SessionLocks()
        self.sessions: dict[str, TailState] = {}

    async def attach_remote(
        self,
        session_id: str,
        transcript_path: Path,
        cwd: str,
        sender: UserProfile,
        address: ChannelAddress,
        impulses: ObjectSendStream[Impulse],
    ) -> tuple[TailState, dict[UUID7, int]]:
        """Register a streamed session and answer where it resumes: the seq
        after the committed floor, recomputed from the durable runs — the
        client holds no cursor of its own. A lingering registration (its
        client died without a close) is replaced; the dead route keeps feeding
        the state it attached, and its commits are idempotent."""
        state = TailState(
            session_id,
            transcript_path,
            asyncio.Event(),
            sender,
            address,
            impulses,
            cwd=cwd,
        )
        thread = await self.session_thread(session_id)
        state.conversation = await self.conversation_manager.ensure(
            thread.id,
            agent_tentacle_id=self.agent_tentacle_id,
            native=True,
            with_run_messages=False,
        )
        state.recorded = state.conversation.native_run_ids
        state.compactions = DeepseekCompactions(
            self.conversation_manager,
            state.conversation,
            session_id,
            source=str(transcript_path),
        )
        state.context_window = await self.conversation_manager.latest_context_window(
            state.conversation.id
        )
        state.floor = committed_floor(state.conversation)
        self.sessions[session_id] = state
        logger.info("session %s: remote tail attached", session_id)
        return state, {state.conversation.id: state.floor + 1}

    def detach_remote(self, state: TailState) -> None:
        """Drop a streamed session's registration. Nothing commits on the way
        out — a dsh turn closes on its own `turn/end` line, so a turn still
        open here is mid-flight, and the next connect re-streams it whole from
        the committed floor."""
        if self.sessions.get(state.session_id) is state:
            del self.sessions[state.session_id]

    async def stop_turn(self, session_id: str) -> None:
        """The turn just stopped — its `Stop` hook fired: wait for the stopped
        turn's streamed close to commit, then ask the drain. Runs detached
        from the hook (dsh's stopping seam waits on the hook serially, ahead
        of the very `turn/end` this waits for). A session no stream covers has
        nothing to settle: its turns land at the next connect."""
        state = self.sessions.get(session_id)
        if state is None:
            return
        state.commit_pulse.clear()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(state.commit_pulse.wait(), STOP_SETTLE_TIMEOUT)
        state.stop_event.set()

    async def shutdown(self) -> None:
        self.sessions.clear()

    async def session_thread(self, session_id: str) -> Thread:
        """Reuse the session thread attributed at authenticated entry."""
        return await self.thread_manager.ensure(
            ThreadKey(
                channel_tentacle_id=self.agent_tentacle_id,
                chat_type="thread",
                chat_id=session_id,
            ),
            native=True,
        )

    async def feed_remote(
        self,
        state: TailState,
        entry: HistoryEntry,
        *,
        files: dict[str, bytes] | None = None,
        over_limit: bool = False,
    ) -> AsyncGenerator[ReactStreamEvent[str]]:
        """Fold one history entry; the route validates the sequence framing."""
        event = entry.event
        state.offset = event.seq + 1
        async with contextlib.aclosing(
            self.process_entry(state, entry, files=files, over_limit=over_limit)
        ) as events:
            async for item in events:
                yield item
        if not state.once and state.catchup_end and state.offset >= state.catchup_end:
            state.catchup_end = 0
            if state.open_turn is not None and state.open_turn.native is not None:
                yield RunActivityChangedEvent(activity="working")

    async def process_entry(
        self,
        state: TailState,
        entry: HistoryEntry,
        *,
        files: dict[str, bytes] | None = None,
        over_limit: bool = False,
    ) -> AsyncGenerator[ReactStreamEvent[str]]:
        """Decode and persist one history entry for the attached session."""
        event = entry.event
        assert state.compactions is not None
        await state.compactions.consume(event)
        if event.type == "compaction/end" and state.open_turn is None:
            await state.compactions.record_memberships()
        if event.seq <= state.floor:
            return
        match event.type:
            case "request/context":
                context = request_route_of(event)
                if context is not None:
                    state.context_window = context.context_window
            case "session/title":
                try:
                    name = SessionTitle.model_validate(event.data).title
                except ValidationError:
                    return
                if not name or not name.strip():
                    return
                conversation = state.conversation
                assert conversation is not None
                async with self.locks.hold(state.session_id):
                    await self.conversation_manager.set_name(conversation, name)
                    thread = await self.session_thread(state.session_id)
                    await self.thread_manager.rename(thread, name, replay=state.replay)
                if state.replay:
                    state.replay_dirty = True
                return
            case "permission/preset":
                preset = permission_preset_of(event)
                await self.record_permission_mode(state, preset)
                if state.open_turn is not None and preset is not None:
                    state.open_turn.permission_mode = preset
                return
        turn = state.open_turn
        prompts: list[PendingPrompt] = []
        prompt = (
            human_prompt(event, files, over_limit=over_limit)
            if event.type == "user/message"
            else None
        )
        match turn:
            case None if prompt is not None:
                state.prompts.append(prompt)
                return
            case None if event.type == "turn/start":
                prompts, state.prompts = state.prompts, []
                turn = await self.begin_turn(state, event, prompts)
                state.open_turn = turn
            case None:
                return
            case _ if prompt is not None:
                prompts.append(prompt)
                turn.prompt_via_gateway |= prompt.via_gateway

        if turn.native is None:
            if event.type == "turn/end":
                state.open_turn = None
                await state.compactions.record_memberships()
            return
        if not turn.accumulator.turn_started:
            yield RunStartedEvent(
                address=state.address, sender=state.sender, external=True
            )
        for prompt in prompts:
            queued = await turn.native.prompt(
                message_id=f"{state.session_id}:message:{prompt.seq}",
                text=prompt.text,
                attachments=prompt.attachments,
                timestamp=prompt.time,
                metadata=prompt.metadata,
            )
            if queued is not None:
                yield queued
        accumulator = turn.accumulator
        written = len(accumulator.messages)
        frame = SessionEventFrame(
            type="session/event",
            session_id=state.session_id,
            event=event,
            view=entry.view,
        )
        for item in accumulator.consume(frame):
            yield item
        stamp(accumulator.messages[written:], event_time(event))
        turn.end_seq = event.seq
        if accumulator.turn_ended:
            state.open_turn = None
            for item in await self.commit_turn(state, turn, event):
                yield item

    async def begin_turn(
        self, state: TailState, event: SessionEvent, prompts: list[PendingPrompt]
    ) -> OpenTurn:
        number = event.data.get("turn") if isinstance(event.data, dict) else None
        number = number if isinstance(number, int) else None
        turn = OpenTurn(
            start_seq=prompts[0].seq if prompts else event.seq,
            end_seq=event.seq,
            prompt_via_gateway=any(prompt.via_gateway for prompt in prompts),
            permission_mode=state.conversation.permission_mode
            if state.conversation is not None
            else None,
            accumulator=DeepseekRunAccumulator(
                context_window=state.context_window,
                conversation_id=state.conversation.id if state.conversation else None,
            ),
        )
        run_key = number if number is not None else turn.start_seq
        turn.native = await NativeRun.open(
            run_id=f"{state.session_id}:{run_key}",
            state=state,
            conversations=self.conversation_manager,
            files=self.files,
            threads=self.thread_manager,
            users=self.users,
            locks=self.locks,
            messages=turn.accumulator.messages,
        )
        return turn

    async def commit_turn(
        self, state: TailState, turn: OpenTurn, event: SessionEvent
    ) -> list[ReactStreamEvent[str]]:
        session_id = state.session_id
        if turn.native is None:
            return []
        end = turn_end_of(event)
        match end:
            case TurnEndData(reason=TurnEndReasonData(kind="interrupted")):
                outcome = "cancelled"
            case TurnEndData(reason=TurnEndReasonData(kind="error")):
                outcome = "failed"
            case _:
                outcome = "completed"
        run_id = turn.native.run_id
        if end is not None and end.turn is not None:
            run_id = f"{session_id}:{end.turn}"
        messages = turn.accumulator.messages
        conversation = state.conversation
        assert conversation is not None
        with deepseek_logfire.span(
            "deepseek.tailer.commit_turn {run_id} [{session_id}]",
            run_id=run_id,
            session_id=session_id,
            start_seq=turn.start_seq,
            end_seq=turn.end_seq,
            messages=len(messages),
        ) as span:
            async with self.locks.hold(session_id, acquire_timeout=COMMIT_LOCK_TIMEOUT):
                run = await self.conversation_manager.record_external_run(
                    conversation,
                    run_id=run_id,
                    messages=messages,
                    name=self.agent_tentacle_id,
                    model_name=(
                        turn.accumulator.route.model
                        if turn.accumulator.route is not None
                        else None
                    ),
                    context_window=turn.accumulator.context_window,
                    context_used=turn.accumulator.context_used,
                    permission_mode=turn.permission_mode,
                    cwd=Path(state.cwd) if state.cwd else None,
                    native_session_id=session_id,
                    source="gateway" if turn.prompt_via_gateway else "local",
                    start_offset=turn.start_seq,
                    end_offset=turn.end_seq,
                )
                span.set_attribute("committed", run is not None)
                if state.compactions is not None:
                    await state.compactions.record_memberships()
                events = await turn.native.close(
                    run,
                    result=turn.accumulator.build_result(run_id, str(conversation.id)),
                    outcome=outcome,
                )
                state.floor = max(state.floor, turn.end_seq)
                state.commit_pulse.set()
                logger.info(
                    "session %s: turn %s synced — %d messages, seqs %d-%d",
                    session_id,
                    run_id,
                    len(messages),
                    turn.start_seq,
                    turn.end_seq,
                )

        return events

    async def record_permission_mode(
        self, state: TailState, preset: str | None
    ) -> None:
        """Keep the conversation's posture at what the session log last said.
        Observed names are retained even when absent from the driven catalog."""
        conversation = state.conversation
        if conversation is None or preset is None:
            return
        if preset == conversation.permission_mode:
            return
        await self.conversation_manager.set_permission_mode(conversation, preset)
