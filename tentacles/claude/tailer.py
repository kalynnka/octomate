"""Assembly of native Claude Code turns from a streamed transcript.

Lines streamed in by `octomate claude tail` feed `ClaudeTranscriptTailer`, which
commits each completed turn as an `ExternalAgentRun`.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from time import monotonic

from anthropic.types import ToolUseBlock
from anyio.abc import ObjectSendStream
from pydantic import UUID7, ValidationError
from pydantic_ai.messages import ModelMessage as PydanticModelMessage
from pydantic_ai.messages import TextContent, UserPromptPart

from octomate.events import (
    RunActivityChangedEvent,
    RunStartedEvent,
    StreamEvents,
    SubagentSettledEvent,
    SubagentStartedEvent,
)
from octomate.managers.conversation import ConversationManager
from octomate.managers.files import FileManager
from octomate.managers.thread import ThreadManager
from octomate.managers.user import UserManager
from octomate.nerve import Impulse
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.messages import ModelRequest, ModelResponse
from octomate.schemas.runs import ExternalAgentRun
from octomate.schemas.thread import (
    ThreadKey,
)
from octomate.schemas.user import UserProfile
from octomate.telemetry import claude_logfire
from octomate.tentacles.locks import SessionLocks
from octomate.tentacles.stream import ReactStreamEvent
from octomate.tentacles.tailer import NativeRun, TranscriptState
from octomate.types.compactions import CompactionTrigger
from tentacles.claude.adapter import (
    ClaudeRunAccumulator,
    map_usage,
    subagent_name,
)
from tentacles.claude.catalog import CLAUDE_PERMISSION_MODES
from tentacles.claude.content import prompt_content
from tentacles.claude.transcript import (
    CompactMetadata,
    TranscriptAiTitleLine,
    TranscriptAssistantLine,
    TranscriptAttachmentLine,
    TranscriptCostStateLine,
    TranscriptCustomTitleLine,
    TranscriptLine,
    TranscriptModelUsage,
    TranscriptSystemLine,
    TranscriptUserLine,
    TranscriptUserMessage,
    prompt_text,
    transcript_line_adapter,
)

logger = logging.getLogger(__name__)

# Bound the wait for the session lock when committing a turn, so a wedged hook holder
# can't hang the stream that feeds it. Timing out propagates — see `close_turn` for
# why a turn that can't commit must stop the tail rather than be skipped past.
COMMIT_LOCK_TIMEOUT = 30.0

# A subagent's final answer line races its synchronous SubagentStop hook — measured
# live, 2 of 3 children had it land ~1-2KB after the hook fired. The event names the
# answer (`last_assistant_message`), so `finish_subagent` drains until the file yields
# it, bounded by this window, then closes with what there is.
SUBAGENT_SETTLE_TIMEOUT = 2.0
SUBAGENT_SETTLE_POLL = 0.2

# Bound `finalize`'s wait for a remote session's drain: the stream route relays the
# finalize to the client, which answers with its EOF — but a client that is gone
# cannot, and the SessionEnd hook this wait sits under must not hang on it. Under the
# hook's own 10s budget; an undrained session's turns wait for the next connect.
REMOTE_DRAIN_TIMEOUT = 5.0

# The user line Claude writes where the person stopped a turn; it ends
# " for tool use]" when a tool was running.
INTERRUPTED = "[Request interrupted by user"


def stamp(messages: list[PydanticModelMessage], timestamp: datetime | None) -> None:
    """Date the messages a transcript record produced by that record's own clock — the
    accumulator stamps `now`, which is wrong for a run replayed off disk
    (`AgentRun.started_at` and displayed times read from these)."""
    if timestamp is None:
        return
    for message in messages:
        message.timestamp = timestamp


@dataclass
class OpenTurn:
    """The turn currently being assembled off the live tail — its accumulator fed line
    by line, its byte range advancing to cover the last transcript line folded in. It
    commits as an `ExternalAgentRun` when the next prompt line or its `Stop` hooks'
    summary line closes it, when its own `Stop` hook reaches `stop_turn`, or at
    `finalize`."""

    prompt_id: str
    source: str | None  # the transcript `entrypoint` (claude-vscode / cli / …)
    # Where the turn's opening prompt line says it ran — the opening line specifically,
    # because a transcript carries a `cwd` on every line and a turn's tools wander into
    # scratchpads and site-packages, so the last line folded in is not where the run
    # happened. Per turn rather than per session, because a session resumed from another
    # directory carries on in that one.
    cwd: str
    start_offset: int  # byte offset of this turn's opening prompt line
    end_offset: int  # byte offset past the last line folded in
    accumulator: ClaudeRunAccumulator
    last_line_uuid: str | None
    permission_mode: str | None  # Permission mode on the turn's opening prompt.
    prior_usage: dict[str, TranscriptModelUsage] | None = None
    native: NativeRun | None = None
    interrupted: bool = False  # The person stopped it; Claude fires no `Stop` then.
    # A child's assistant lines, by uuid: a result line names the one it answers.
    calls: set[str] = field(default_factory=set)


@dataclass
class SubagentTail:
    """One subagent transcript's cursor within a session's tail. A subagent writes its
    own file (`<session>/subagents/agent-<agentId>.jsonl`), so it gets its own byte
    cursor, conversation, and open turn. Its turns frame on `promptId` change: subagent files
    carry no `promptSource`, and a resumed subagent's next turn may open on a
    tool-result line, not a prompt. A result that answers a call of the open turn
    stays in it whatever id it carries."""

    agent_id: str
    path: Path
    catchup_end: int = 0  # Child transcript length at registration.
    offset: int = 0
    # The parent's call this child answers, when the client's meta file names it.
    call_id: str | None = None
    conversation: Conversation | None = None
    recorded: set[str] = field(default_factory=set)  # child run ids already committed
    open_turn: OpenTurn | None = None
    last_item_id: str | None = None
    compact_metadata: CompactMetadata | None = None
    compactions_pending: bool = False
    omitted_uuids: set[str] = field(default_factory=set)


@dataclass
class TailState(TranscriptState):
    """One streamed session: its transcript lives on the client machine that streams
    it (`octomate claude tail`); the stream route feeds `feed_remote`, which drives
    the per-line assembly. `transcript_path` is the client's claim in the client's
    own namespace, a label never opened here — as are the subagent tails' paths."""

    open_turn: OpenTurn | None = None
    model_usage: dict[str, TranscriptModelUsage] | None = field(default_factory=dict)
    last_item_id: str | None = None
    compact_metadata: CompactMetadata | None = None
    compactions_pending: bool = False
    omitted_uuids: set[str] = field(default_factory=set)
    subagents: dict[str, SubagentTail] = field(default_factory=dict)
    # Claude can repeat the same Agent tool result under a later prompt ID.
    spawn_agents: dict[str, str] = field(default_factory=dict)
    # Task names waiting for the result or child metadata to identify the conversation.
    spawn_names: dict[str, str] = field(default_factory=dict)
    # The children already recorded when this connection attached, by spawning
    # call: their hooks fired on an earlier one, so a re-streamed turn says so.
    known_spawns: dict[str, str] = field(default_factory=dict)
    # The prompt id of a turn whose `Stop` hook fired (`stop_turn`): commit it without
    # waiting for the next prompt line — but commit nothing newer, so a prompt queued
    # into the drain window is left open for the next connect to re-stream.
    drain_turn: str | None = None
    # Set once the session's trailing turns are committed (`finish_remote`), so
    # `finalize` can bound its wait for the client's drain.
    drained: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def subagents_dir(self) -> Path:
        # `<slug>/<session-id>.jsonl` keeps its subagents at `<slug>/<session-id>/subagents`.
        return self.transcript_path.with_suffix("") / "subagents"


class ClaudeTranscriptTailer:
    """Assembles Claude turns from transcript lines streamed in by `octomate claude
    tail` — the only assembler: the server never opens a transcript, even for a
    session on this machine. Hooks can reserve empty runs, but only the transcript
    produces model messages and ledger rows.

    Each framed line feeds a `ClaudeRunAccumulator` — the same translation the live
    tentacle and the whole-file restore use — driving two decoupled sinks:

    - **durable** — one `ExternalAgentRun` per completed turn, carrying the byte range it
      was built from, filling any empty run reserved by a hook. Older hook sketches
      are replaced for compatibility. Idempotent by `prompt_id`.
    - **live** — uncommitted parent turns yield the same events as a driven run.
      The result and end follow the committed reply binding. Replay reaches the
      native thread without waking a reflex until a turn crosses into live work.

    A turn commits on a proven boundary: the next prompt line, or the drained `eof`
    a relayed `Stop`/`SessionEnd` asks the client for — the transcript is flushed
    before Claude fires those hooks. Nothing newer than a stopped turn commits early
    (`drain_turn`), and the tail process exits once the stopped turn is durable; the
    next prompt's launcher spawns a fresh one. The committed runs' offsets are what
    a reconnecting client is told to resume from, so a connection that drops
    mid-stream leaves its open turn for the next connect to re-stream.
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
        # Per-session locks, shared with the hook ingest when wired together, so a turn's
        # run commit here can't race a hook reserving the same run. Its own registry when the tailer runs standalone.
        self.locks = locks if locks is not None else SessionLocks()
        self.sessions: dict[str, TailState] = {}
        # A new tail attaches each turn, often past the user's last rename.
        self.manually_named_sessions: set[str] = set()
        # Each session's subagents that started and have not settled, as its hooks
        # report them. An interrupted one settles here, where its marker is read.
        self.working_subagents: dict[str, list[str]] = {}
        # Sessions whose `SessionEnd` fired and that no prompt has reopened: a tail
        # that attaches to one has only its last lines to drain.
        self.ended: set[str] = set()

    async def stop_turn(self, session_id: str, prompt_id: str | None) -> None:
        """The turn just stopped — its `Stop` hook fired: drain it now instead of
        waiting for the next prompt line to close it.

        The stream route relays `finalize` on `stop_event`, the client ships its
        final lines and answers `eof`, and `finish_remote` commits the stopped turn —
        the tail process exits, and the next prompt's launcher spawns a fresh one.
        Scoped by `prompt_id` so nothing newer than the stopped turn ever commits
        early; without one there is nothing to scope, and the turn keeps its old
        boundary. A session no stream covers has nothing to drain.
        """
        if prompt_id is None:
            return
        state = self.sessions.get(session_id)
        if state is None:
            return
        state.drain_turn = prompt_id
        state.stop_event.set()

    async def finalize(self, session_id: str) -> None:
        """End a session (`SessionEnd`): relay the drain to its stream — the route
        watches `stop_event` and sends the client `finalize`; the client drains,
        answers `eof`, and `finish_remote` commits the trailing turns and sets
        `drained`. The wait is bounded: a client that is gone leaves its turns for
        the next connect, and the SessionEnd hook must not hang on it. A session no
        stream covers has nothing to finalize."""
        self.ended.add(session_id)
        state = self.sessions.get(session_id)
        if state is None:
            return
        state.stop_event.set()
        try:
            await asyncio.wait_for(state.drained.wait(), REMOTE_DRAIN_TIMEOUT)
        except TimeoutError:
            logger.warning(
                "session %s: remote tail did not drain within %ss; its trailing "
                "turns are left for the next connect to recover",
                session_id,
                REMOTE_DRAIN_TIMEOUT,
            )

    async def shutdown(self) -> None:
        self.sessions.clear()
        self.manually_named_sessions.clear()

    async def attach_remote(
        self,
        session_id: str,
        transcript_path: Path,
        sender: UserProfile,
        address: ChannelAddress,
        impulses: ObjectSendStream[Impulse],
    ) -> tuple[TailState, dict[UUID7, int]]:
        """Register a streamed session and answer where each of its files resumes.

        The offsets are recomputed from the committed runs, per file: the session
        and each known subagent under its own conversation UUID. The client asks
        again on reconnect. A lingering registration (its client died without a close) is
        replaced; the dead route feeds the state object it attached, and its commits
        are idempotent.
        """
        state = TailState(
            session_id=session_id,
            transcript_path=transcript_path,
            stop_event=asyncio.Event(),
            sender=sender,
            address=address,
            impulses=impulses,
        )
        await self.prepare(state)

        conversation = state.conversation
        if conversation is None:
            raise RuntimeError(f"session {session_id} prepared without a conversation")
        state.offset = max(
            (
                run.end_offset or 0
                for run in conversation.runs
                if isinstance(run, ExternalAgentRun)
            ),
            default=0,
        )
        # Resume before the trailing cost-state record to recover the baseline.
        if state.offset:
            state.model_usage = None
        offsets: dict[UUID7, int] = {conversation.id: state.offset}
        for child in await self.conversation_manager.subagents(
            conversation.id, with_run_messages=False
        ):
            if not child.subagent_id:
                continue
            tail = self.subagent_tail(state, child.subagent_id)
            tail.conversation = child
            tail.recorded = child.native_run_ids
            tail.offset = max(
                (
                    run.end_offset or 0
                    for run in child.runs
                    if isinstance(run, ExternalAgentRun)
                ),
                default=0,
            )
            state.known_spawns.update(
                (run.parent_tool_call_id, child.subagent_id)
                for run in child.runs
                if run.parent_tool_call_id
            )
            offsets[child.id] = tail.offset
        state.spawn_agents.update(state.known_spawns)
        self.sessions[session_id] = state
        logger.info(
            "session %s: remote tail attached, resuming at %s", session_id, offsets
        )
        return state, offsets

    async def feed_remote(
        self, state: TailState, agent_id: str | None, raw: str, start: int, end: int
    ) -> AsyncGenerator[ReactStreamEvent[str]]:
        """Advance a remote session by one framed line — the pumps' per-line body,
        against offsets the client measured in its own file. Takes the state rather
        than a session id so a superseded connection keeps feeding the state it
        attached, never whoever registered after it."""
        if agent_id is None:
            state.offset = end
            line = self.parse_line(raw, state.session_id)
            if line is not None:
                async for event in self.process_line(state, line, start, end):
                    yield event
            if not state.once and state.catchup_end and end >= state.catchup_end:
                state.catchup_end = 0
                if state.open_turn is not None and state.open_turn.native is not None:
                    yield RunActivityChangedEvent(activity="working")
            return
        tail = self.subagent_tail(state, agent_id)
        if tail.conversation is None:
            await self.prepare_subagent(state, tail)
        tail.offset = end
        line = self.parse_line(raw, state.session_id)
        if line is not None:
            await self.process_subagent_line(state, tail, line, start, end)

    async def finish_remote(self, state: TailState) -> list[ReactStreamEvent[str]]:
        """A remote session's clean end — the client drained to EOF and said `eof`.

        After the session's own end (`finalize` relayed at `SessionEnd`, or the idle
        drain), commit everything still open. After a relayed `Stop` (`drain_turn`
        set), commit only the stopped turn: a prompt queued into the drain window is
        left open to re-stream whole on the next connect, and subagent turns keep
        their own boundary — `SubagentStop` commits them, and force-closing here
        would truncate a background child still running across turns. Either way,
        release any finalize waiter and reclaim the registry slot."""
        try:
            if state.drain_turn is None:
                events = await self.close_turn(state)
                await self.close_subagent_turns(state)
                return events
            turn = state.open_turn
            if turn is not None and turn.prompt_id == state.drain_turn:
                return await self.close_turn(state)
            return []
        finally:
            state.drained.set()
            self.detach_remote(state)

    def detach_remote(self, state: TailState) -> None:
        """Drop a remote session's registration without committing anything: the
        connection died mid-stream, so its open turns' bytes were never provably
        complete. The next connect resumes from the committed offsets and re-streams
        them."""
        if self.sessions.get(state.session_id) is state:
            del self.sessions[state.session_id]

    async def prepare(self, state: TailState) -> None:
        """Resolve the session's conversation and seed the committed-turn guard from it,
        so a resume never re-commits a run the last run already wrote."""
        state.conversation = await self.ensure_session(state.session_id)
        state.recorded = state.conversation.native_run_ids
        previous = max(
            (
                run
                for run in state.conversation.runs
                if isinstance(run, ExternalAgentRun) and run.end_offset is not None
            ),
            key=lambda run: run.end_offset or 0,
            default=None,
        )
        state.last_item_id = previous.last_line_uuid if previous is not None else None

    async def ensure_session(self, session_id: str) -> Conversation:
        """Map a native Claude session id to its Octomate home — the session's thread and
        the conversation hanging off it — creating either if this is its first sighting."""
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

    @staticmethod
    def parse_line(raw: str | bytes, session_id: str) -> TranscriptLine | None:
        """One typed line, or None for a blank / malformed / unmodeled one — skipped
        but never allowed to wedge ingest; the caller advances its cursor either way."""
        stripped = raw.strip()
        if not stripped:
            return None
        try:
            return transcript_line_adapter.validate_json(stripped)
        except ValidationError:
            logger.debug(
                "skipping unmodeled/malformed transcript line in session %s",
                session_id,
            )
            return None

    async def process_line(
        self, state: TailState, line: TranscriptLine, start: int, end: int
    ) -> AsyncGenerator[ReactStreamEvent[str]]:
        """Route one typed line: a `prompt_source` user line opens a turn (closing the
        previous one); other user (tool-result) and assistant lines fold into the open
        turn, and a `stop_hook_summary` closes it. Inline `is_sidechain` lines are
        skipped — transcripts since 2.1.177 keep subagents in their own files
        (`pump_subagents`), so this guards only against an older transcript's inline
        relics."""
        match line:
            case TranscriptUserLine(is_sidechain=False, is_compact_summary=True):
                await self.record_compaction(state, line, start, end)
            case TranscriptUserLine(is_sidechain=False):
                state.last_item_id = line.uuid
                await self.harvest_subagent_call(state, line)
                if line.prompt_source is not None:
                    for event in await self.close_turn(state):
                        yield event
                    await self.record_permission_mode(state, line.permission_mode)
                    async for event in self.begin_turn(state, line, start, end):
                        yield event
                elif state.open_turn is not None:
                    async for event in self.fold(state, line, end):
                        yield event
                if state.open_turn is not None and state.open_turn.interrupted:
                    for event in await self.close_turn(state):
                        yield event
            case TranscriptAssistantLine(is_sidechain=False):
                state.last_item_id = line.uuid
                if state.open_turn is not None:
                    async for event in self.fold(state, line, end):
                        yield event
            case TranscriptSystemLine():
                state.omitted_uuids.add(line.uuid)
                if line.is_sidechain:
                    return
                match line.subtype:
                    case "compact_boundary":
                        await self.record_compaction(state, line, start, end)
                    case "stop_hook_summary":
                        for event in await self.close_turn(state):
                            yield event
            case TranscriptCostStateLine(session_id=state_id) if (
                state_id == state.session_id
            ):
                state.model_usage = line.model_usage
            case TranscriptAiTitleLine() | TranscriptCustomTitleLine():
                await self.record_title(state, line)
            case TranscriptAttachmentLine(is_sidechain=False):
                if (event := await self.fold_attachment(state, line, end)) is not None:
                    yield event

    async def record_compaction(
        self,
        state: TailState,
        line: TranscriptSystemLine | TranscriptUserLine,
        start: int,
        end: int,
        *,
        tail: SubagentTail | None = None,
    ) -> None:
        """Keep the boundary and its following summary outside model runs and chat."""
        conversation = tail.conversation if tail is not None else state.conversation
        assert conversation is not None
        messages: list[ModelRequest | ModelResponse] = []
        trigger: CompactionTrigger = "unknown"
        if isinstance(line, TranscriptSystemLine):
            if line.compact_metadata is None:
                return
            native_compaction_id = line.uuid
            trigger = line.compact_metadata.trigger
            (tail or state).compact_metadata = line.compact_metadata
        else:
            native_compaction_id = line.parent_uuid
            if native_compaction_id is None:
                return
            metadata = (tail or state).compact_metadata
            context = (
                metadata.context(
                    line.uuid,
                    (tail or state).last_item_id,
                    (tail or state).omitted_uuids,
                )
                if metadata is not None
                else None
            )
            messages.append(
                ModelRequest(
                    parts=[
                        UserPromptPart(
                            prompt_text(line.message), timestamp=line.timestamp
                        )
                    ],
                    timestamp=line.timestamp,
                    metadata={
                        "native_item_ids": [line.uuid],
                        **(
                            {"compaction_context": context.model_dump(mode="json")}
                            if context is not None
                            else {}
                        ),
                    },
                )
            )
        await self.conversation_manager.record_external_compaction(
            conversation,
            native_session_id=state.session_id,
            native_compaction_id=native_compaction_id,
            trigger=trigger,
            source=str(tail.path if tail is not None else state.transcript_path),
            start_offset=start,
            end_offset=end,
            happened_at=line.timestamp,
            messages=messages,
        )
        if isinstance(line, TranscriptUserLine):
            (tail or state).last_item_id = line.uuid
            (tail or state).compactions_pending = True
            turn = (tail or state).open_turn
            if turn is None:
                await self.conversation_manager.record_native_memberships(
                    conversation, state.session_id
                )
                (tail or state).compactions_pending = False

    async def record_title(
        self, state: TailState, line: TranscriptAiTitleLine | TranscriptCustomTitleLine
    ) -> None:
        """The latest manual name takes precedence over generated titles."""
        conversation = state.conversation
        if conversation is None or line.session_id != state.session_id:
            return
        match line:
            case TranscriptCustomTitleLine():
                title = line.custom_title.strip()
                if title:
                    self.manually_named_sessions.add(state.session_id)
            case TranscriptAiTitleLine():
                if state.session_id in self.manually_named_sessions:
                    return
                title = line.ai_title.strip()
        if not title or conversation.name == title:
            return
        await self.conversation_manager.set_name(conversation, title)
        thread = await self.thread_manager.ensure(
            ThreadKey(
                channel_tentacle_id=self.agent_tentacle_id,
                chat_type="thread",
                chat_id=state.session_id,
            )
        )
        await self.thread_manager.rename(thread, title, replay=state.replay)
        if state.replay:
            state.replay_dirty = True

    async def harvest_subagent_call(
        self, state: TailState, line: TranscriptUserLine
    ) -> None:
        """Record the spawn as soon as the parent's result identifies the child and
        tool call. Its transcript can arrive on a different connection."""
        result = line.tool_use_result
        if not isinstance(result, dict):
            return
        agent_id = result.get("agentId")
        if not isinstance(agent_id, str) or not agent_id:
            return
        content = line.message.content
        if not isinstance(content, list):
            return
        tool_use_id = next(
            (
                block.get("tool_use_id")
                for block in content
                if isinstance(block, dict) and block.get("type") == "tool_result"
            ),
            None,
        )
        if not isinstance(tool_use_id, str):
            return
        await self.record_spawn(
            state, self.subagent_tail(state, agent_id), line.prompt_id, tool_use_id
        )

    async def record_spawn(
        self, state: TailState, tail: SubagentTail, prompt_id: str, call_id: str
    ) -> None:
        """Reserve the child's run under the parent's turn, linked to the call it
        answers. Once per call: two sources can name the same one."""
        async with self.locks.hold(state.session_id):
            if call_id in state.spawn_agents:
                return
            conversation = tail.conversation or await self.prepare_subagent(state, tail)
            name = state.spawn_names.pop(call_id, None)
            if name:
                await self.name_subagent(state, tail, name)
            await self.conversation_manager.record_external_run(
                conversation,
                run_id=f"{tail.agent_id}:{prompt_id}",
                native_session_id=tail.agent_id,
                parent_run_id=prompt_id,
                parent_tool_call_id=call_id,
            )
            state.spawn_agents[call_id] = tail.agent_id

    async def fold(
        self,
        state: TailState,
        line: TranscriptAssistantLine | TranscriptUserLine,
        end: int,
    ) -> AsyncGenerator[StreamEvents[str]]:
        """Fold a line into the open turn: consume it (pushing its live events) and
        extend the turn's byte range and provenance to cover it."""
        turn = state.open_turn
        if turn is None:
            raise RuntimeError(f"session {state.session_id}: no open turn to fold into")
        if turn.native is None:
            return
        written = len(turn.accumulator.messages)
        if (
            isinstance(line, TranscriptUserLine)
            and line.session_id == state.session_id
            and line.prompt_id == turn.prompt_id
        ):
            match line.mcp_meta, line.message.content:
                case {"_meta": dict() as meta}, [
                    {"type": "tool_result", "tool_use_id": str() as call_id}
                ] if turn.accumulator.tool_names.get(call_id, "").startswith(
                    "mcp__octomate__"
                ):
                    turn.native.observe_app(call_id, meta)
        if isinstance(line, TranscriptUserLine):
            text = prompt_text(line.message)
            attachments = line.attachments()
            if text or attachments:
                turn.interrupted = text.startswith(INTERRUPTED)
                event = await turn.native.prompt(
                    message_id=line.uuid,
                    text=prompt_content(text, line.origin),
                    attachments=attachments,
                    timestamp=line.timestamp,
                    metadata={"native_item_ids": [line.uuid]},
                    actor_kind="system" if turn.interrupted else "human",
                )
                if event is not None:
                    yield event
        async for event in turn.accumulator.stream(
            line,
            conversation=state.conversation,
            conversations=self.conversation_manager,
        ):
            yield event
        stamp(turn.accumulator.messages[written:], line.timestamp)
        turn.end_offset = end
        turn.last_line_uuid = line.uuid
        if isinstance(line, TranscriptAssistantLine):
            async for event in self.observe_subagent_calls(state, line):
                yield event

    async def name_subagent(
        self, state: TailState, tail: SubagentTail, name: str
    ) -> None:
        child = tail.conversation
        if child is None or child.name:
            return
        await self.conversation_manager.set_name(child, name)
        # The child's file can reach us before its parent names the task.
        if tail.open_turn is not None or tail.recorded:
            if state.replay or tail.offset <= tail.catchup_end:
                state.replay_dirty = True
            else:
                self.thread_manager.publish_subagent(
                    state.sender.user_id,
                    child,
                    status=None if tail.open_turn is not None else "completed",
                )

    async def observe_subagent_calls(
        self, state: TailState, line: TranscriptAssistantLine
    ) -> AsyncGenerator[StreamEvents[str]]:
        """Keep the task title until the child is identified, and announce a
        previously recorded child again when its spawning call is re-streamed."""
        working = self.working_subagents.get(state.session_id, [])
        for block in line.message.content:
            if not isinstance(block, ToolUseBlock):
                continue
            if name := subagent_name(block):
                agent_id = state.spawn_agents.get(block.id)
                if agent_id is None:
                    state.spawn_names[block.id] = name
                    continue
                await self.name_subagent(state, state.subagents[agent_id], name)
            if block.id not in state.known_spawns:
                continue
            agent_id = state.known_spawns[block.id]
            kind = block.input.get("subagent_type")
            yield SubagentStartedEvent(
                invocation_id=agent_id,
                kind="subagent",
                name=kind if isinstance(kind, str) else "Claude",
            )
            if agent_id not in working:
                yield SubagentSettledEvent(invocation_id=agent_id, status="completed")

    async def fold_attachment(
        self, state: TailState, line: TranscriptAttachmentLine, end: int
    ) -> StreamEvents[str] | None:
        """Record human steering and peer hand-backs, excluding harness context."""
        turn = state.open_turn
        attached = line.attachment
        if turn is None or turn.native is None or attached.prompt is None:
            return None
        if attached.origin is None:
            return None
        message = TranscriptUserMessage(role="user", content=attached.prompt)
        text = prompt_content(prompt_text(message), attached.origin)
        match attached.origin.kind:
            case "human" if attached.type == "queued_command":
                attachments = message.attachments()
                if not attachments:
                    return None
            case "peer" if isinstance(text, TextContent):
                attachments = []
            case _:
                return None
        event = await turn.native.prompt(
            message_id=line.uuid,
            text=text,
            attachments=attachments,
            timestamp=line.timestamp,
            metadata={"native_item_ids": [line.uuid]},
        )
        turn.end_offset = end
        return event

    async def record_permission_mode(
        self, state: TailState, permission_mode: str | None
    ) -> None:
        """Keep the conversation's posture at what the session's own transcript says.

        Every prompt line carries the mode that turn ran under, so a ⇧⇥ in the client
        reaches Octomate on the operator's next message. Observed, never set: nothing
        here can change a running client's mode, and the console shows it read-only.

        A mode Claude has that this build's vocabulary does not is skipped rather than
        stored — the column is validated on read, so an unknown one would take the
        conversation out of circulation instead of merely being unrecognized.
        """
        conversation = state.conversation
        if conversation is None or permission_mode is None:
            return
        if permission_mode == conversation.permission_mode:
            return
        if permission_mode not in CLAUDE_PERMISSION_MODES:
            logger.debug(
                "session %s reports permission mode %r, which this build does not "
                "model; leaving the conversation at %r",
                state.session_id,
                permission_mode,
                conversation.permission_mode,
            )
            return
        await self.conversation_manager.set_permission_mode(
            conversation, permission_mode
        )

    async def begin_turn(
        self, state: TailState, line: TranscriptUserLine, start: int, end: int
    ) -> AsyncGenerator[StreamEvents[str]]:
        """Open the native lifecycle at the transcript's prompt boundary."""
        accumulator = ClaudeRunAccumulator()
        native = await NativeRun.open(
            run_id=line.prompt_id,
            state=state,
            conversations=self.conversation_manager,
            files=self.files,
            threads=self.thread_manager,
            users=self.users,
            locks=self.locks,
            messages=accumulator.messages,
        )
        state.open_turn = OpenTurn(
            prompt_id=line.prompt_id,
            source=line.entrypoint,
            cwd=line.cwd,
            start_offset=start,
            end_offset=end,
            accumulator=accumulator,
            last_line_uuid=line.uuid,
            permission_mode=line.permission_mode,
            prior_usage=state.model_usage,
            native=native,
        )
        state.model_usage = None

        if native is None:
            return
        yield RunStartedEvent(address=state.address, sender=state.sender, external=True)
        event = await native.prompt(
            message_id=line.prompt_id,
            text=prompt_content(prompt_text(line.message), line.origin),
            attachments=line.attachments(),
            timestamp=line.timestamp,
            metadata={"native_item_ids": [line.uuid]},
        )
        if event is not None:
            yield event

    async def close_turn(self, state: TailState) -> list[ReactStreamEvent[str]]:
        """Commit the open turn as an `ExternalAgentRun` with its byte range, then bind
        the turn's human-ledger rows to it. Idempotent by `prompt_id`, so a re-driven
        overlap after a resume is a safe no-op. Held under the session lock so the commit
        cannot race a hook reserving the same turn.

        A commit that cannot be made propagates instead of being skipped past. A
        reconnect resumes from the last committed turn's `end_offset`, which only
        points at the right bytes while the committed turns are the *earliest* ones:
        skipping a turn and streaming on would let a later turn push that mark past
        the gap, stranding the skipped turn where no re-stream could reach it.
        Failing keeps the mark honest — the next connect re-streams the turn from
        there and commits it.
        """
        turn = state.open_turn
        state.open_turn = None
        if turn is None or turn.native is None:
            if state.compactions_pending and state.conversation is not None:
                await self.conversation_manager.record_native_memberships(
                    state.conversation, state.session_id
                )
                state.compactions_pending = False
            return []
        conversation = state.conversation
        if conversation is None:
            raise RuntimeError(f"session {state.session_id} has no conversation")
        if state.model_usage and turn.prior_usage is not None:
            model = turn.accumulator.model_name or ""
            if current := state.model_usage.get(model):
                turn.accumulator.apply_turn_usage(
                    map_usage(current.since(turn.prior_usage.get(model)))
                )
        with claude_logfire.span(
            "claude.tailer.commit_turn {prompt_id} [{session_id}]",
            prompt_id=turn.prompt_id,
            session_id=state.session_id,
            start_offset=turn.start_offset,
            end_offset=turn.end_offset,
            messages=len(turn.accumulator.messages),
        ) as span:
            async with self.locks.hold(
                state.session_id, acquire_timeout=COMMIT_LOCK_TIMEOUT
            ):
                run = await self.conversation_manager.record_external_run(
                    conversation,
                    run_id=turn.prompt_id,
                    messages=turn.accumulator.messages,
                    name=self.agent_tentacle_id,
                    model_name=turn.accumulator.model_name,
                    context_window=turn.accumulator.context_window,
                    context_used=turn.accumulator.context_used,
                    permission_mode=turn.permission_mode,
                    cwd=Path(turn.cwd) if turn.cwd else None,
                    native_session_id=state.session_id,
                    source=turn.source,
                    start_offset=turn.start_offset,
                    end_offset=turn.end_offset,
                    last_line_uuid=turn.last_line_uuid,
                )
                span.set_attribute("committed", run is not None)
                if state.compactions_pending:
                    await self.conversation_manager.record_native_memberships(
                        conversation, state.session_id
                    )
                    state.compactions_pending = False
                events = await turn.native.close(
                    run,
                    result=turn.accumulator.build_result(
                        turn.prompt_id, str(conversation.id)
                    ),
                    outcome="cancelled" if turn.interrupted else "completed",
                )
                logger.info(
                    "session %s: turn %s synced — %d messages, bytes %d-%d",
                    state.session_id,
                    turn.prompt_id,
                    len(turn.accumulator.messages),
                    turn.start_offset,
                    turn.end_offset,
                )
        return events

    @staticmethod
    def subagent_tail(state: TailState, agent_id: str) -> SubagentTail:
        tail = state.subagents.get(agent_id)
        if tail is None:
            tail = SubagentTail(
                agent_id=agent_id,
                path=state.subagents_dir / f"agent-{agent_id}.jsonl",
            )
            state.subagents[agent_id] = tail
        return tail

    async def finish_subagent(
        self, session_id: str, agent_id: str, *, final_answer: str | None = None
    ) -> str:
        """Drain and commit one subagent on its `SubagentStop` — the child's
        `finalize`, which a Claude child needs: its turns frame on promptId change,
        so nothing in its own file closes the last one. The hook is synchronous but
        the transcript writer is not: the final answer line races it (measured:
        usually loses by ~1-2KB). The child's lines arrive through `feed_remote` on
        their own; when the event names the answer, wait until the stream yields it,
        bounded so a mismatch can never hang the pipe — `tail.offset` says whether
        the writer has gone quiet. A session no stream covers has nothing to
        settle. Returns the answer the committed turn ended on."""
        state = self.sessions.get(session_id)
        if state is None:
            return ""
        if state.conversation is None:
            await self.prepare(state)
        tail = self.subagent_tail(state, agent_id)
        # The turn this stop is for. If a resume arrives inside the settle window,
        # the stream itself closes this turn on the promptId change and opens the
        # next — which must NOT be committed by this stop, mid-flight.
        target = tail.open_turn
        deadline = monotonic() + SUBAGENT_SETTLE_TIMEOUT
        quiet = 0
        while not self.subagent_settled(tail, final_answer):
            if quiet >= 2:
                break  # writer went silent: the file is as final as it gets
            if monotonic() >= deadline:
                logger.warning(
                    "session %s: subagent %s kept writing past the settle window "
                    "without yielding its announced answer; committing what it "
                    "reached",
                    session_id,
                    agent_id,
                )
                break
            before = tail.offset
            await asyncio.sleep(SUBAGENT_SETTLE_POLL)
            quiet = quiet + 1 if tail.offset == before else 0
        turn = target or tail.open_turn
        if target is None or tail.open_turn is target:
            await self.close_subagent_turn(state, tail)
        return turn.accumulator.result_text if turn is not None else ""

    @staticmethod
    def subagent_settled(tail: SubagentTail, final_answer: str | None) -> bool:
        """The fast path: the drained turn already carries the exact answer the
        stop event announced. Divergence (a truncated or differently-joined hook
        payload — no contract promises byte equality) is not an error: the caller's
        byte-quiescence fallback settles those, so strictness here only ever costs
        one extra poll beat, never a wrong commit."""
        if final_answer is None:
            return False  # nothing announced; quiescence decides
        turn = tail.open_turn
        if turn is None:
            return False
        return turn.accumulator.result_text.strip() == final_answer.strip()

    async def prepare_subagent(
        self, state: TailState, tail: SubagentTail
    ) -> Conversation:
        """Resolve the child's conversation under the session's thread and seed its
        committed-turn guard — the first time this child's lines are fed."""
        parent = state.conversation
        if parent is None:
            raise RuntimeError(f"session {state.session_id} has no conversation")
        tail.conversation = await self.conversation_manager.ensure(
            parent.thread_id,
            agent_tentacle_id=self.agent_tentacle_id,
            native=True,
            with_run_messages=False,
            subagent_id=tail.agent_id,
            parent_conversation_id=parent.id,
        )
        tail.recorded = tail.conversation.native_run_ids
        previous = max(
            (
                run
                for run in tail.conversation.runs
                if isinstance(run, ExternalAgentRun) and run.end_offset is not None
            ),
            key=lambda run: run.end_offset or 0,
            default=None,
        )
        tail.last_item_id = previous.last_line_uuid if previous is not None else None
        return tail.conversation

    async def process_subagent_line(
        self,
        state: TailState,
        tail: SubagentTail,
        line: TranscriptLine,
        start: int,
        end: int,
    ) -> None:
        """Frame a subagent's turns on `promptId` change — the only marker its file
        carries (`promptSource` is absent, and every line is `is_sidechain`, so
        neither parent rule applies). Each turn's `promptId` is the *parent* turn
        that drove it; a resumed subagent opens its next turn on whatever user line
        arrives first, which is measured to be a tool result, not a prompt.

        A result stays with its call. A background child works on while its parent
        takes the next prompt, and the results it writes then carry that prompt's
        id: splitting there would cut one piece of work in two."""
        match line:
            case (
                TranscriptSystemLine(subtype="compact_boundary")
                | TranscriptUserLine(is_compact_summary=True)
            ):
                await self.record_compaction(state, line, start, end, tail=tail)
            case TranscriptUserLine():
                tail.last_item_id = line.uuid
                if start == 0 and tail.call_id:
                    # An interrupted call's result never names this child; its meta file did.
                    await self.record_spawn(state, tail, line.prompt_id, tail.call_id)
                turn = tail.open_turn
                if turn is not None and (
                    line.prompt_id == turn.prompt_id
                    or line.source_tool_assistant_uuid in turn.calls
                ):
                    await self.fold_subagent(tail, line, end)
                else:
                    await self.close_subagent_turn(state, tail)
                    tail.open_turn = self.begin_subagent_turn(line, start, end)
                    if (
                        tail.conversation is not None
                        and f"{tail.agent_id}:{line.prompt_id}" not in tail.recorded
                    ):
                        if state.replay or end <= tail.catchup_end:
                            state.replay_dirty = True
                        else:
                            self.thread_manager.publish_subagent(
                                state.sender.user_id, tail.conversation
                            )
                working = self.working_subagents.get(state.session_id, [])
                if (
                    prompt_text(line.message).startswith(INTERRUPTED)
                    and tail.agent_id in working
                ):
                    # Claude writes the marker into the child's own file and fires no hook.
                    await self.close_subagent_turn(state, tail, interrupted=True)
                    working.remove(tail.agent_id)
                    await state.impulses.send(
                        Impulse(
                            SubagentSettledEvent(
                                invocation_id=tail.agent_id, status="cancelled"
                            ),
                            state.address,
                            replay=end <= tail.catchup_end,
                        )
                    )
            case TranscriptAssistantLine():
                tail.last_item_id = line.uuid
                if tail.open_turn is not None:
                    await self.fold_subagent(tail, line, end)
            case TranscriptSystemLine():
                tail.omitted_uuids.add(line.uuid)

    def begin_subagent_turn(
        self, line: TranscriptUserLine, start: int, end: int
    ) -> OpenTurn:
        accumulator = ClaudeRunAccumulator()
        text = prompt_text(line.message)
        if text:
            accumulator.begin(text)
            accumulator.messages[0].metadata = {"native_item_ids": [line.uuid]}
        # The opener may itself carry tool results (a resumed subagent's turn opens on
        # one); consuming is a no-op for a plain prompt line.
        for _ in accumulator.consume(line):
            pass
        stamp(accumulator.messages, line.timestamp)
        return OpenTurn(
            prompt_id=line.prompt_id,
            source=line.entrypoint,
            cwd=line.cwd,
            start_offset=start,
            end_offset=end,
            accumulator=accumulator,
            last_line_uuid=line.uuid,
            permission_mode=line.permission_mode,
        )

    async def fold_subagent(
        self,
        tail: SubagentTail,
        line: TranscriptAssistantLine | TranscriptUserLine,
        end: int,
    ) -> None:
        """Fold a line into the child's open turn. Events are consumed, not emitted:
        the live stream is the parent timeline's; fanning child events into it would
        interleave two timelines under one label."""
        turn = tail.open_turn
        if turn is None:
            raise RuntimeError(f"subagent {tail.agent_id}: no open turn to fold into")
        written = len(turn.accumulator.messages)
        async for _ in turn.accumulator.stream(
            line,
            conversation=tail.conversation,
            conversations=self.conversation_manager,
        ):
            pass
        stamp(turn.accumulator.messages[written:], line.timestamp)
        turn.end_offset = end
        turn.last_line_uuid = line.uuid
        if isinstance(line, TranscriptAssistantLine):
            turn.calls.add(line.uuid)

    async def close_subagent_turn(
        self, state: TailState, tail: SubagentTail, *, interrupted: bool = False
    ) -> None:
        """Commit the child's open turn as a child run: keyed `<agentId>:<promptId>`
        (which subagent, which parent turn — a bare `promptId` would collide with the
        parent run it belongs to), linked by `parent_run_id` = that `promptId` and the
        harvested spawning call. A subagent has no human prompt or answer, so it never
        touches the ledger."""
        turn = tail.open_turn
        tail.open_turn = None
        if turn is None:
            return
        run_id = f"{tail.agent_id}:{turn.prompt_id}"
        if run_id in tail.recorded or not turn.accumulator.messages:
            return
        conversation = tail.conversation
        if conversation is None:
            raise RuntimeError(f"subagent {tail.agent_id} has no conversation")
        with claude_logfire.span(
            "claude.tailer.commit_subagent_turn {run_id} [{session_id}]",
            run_id=run_id,
            session_id=state.session_id,
            start_offset=turn.start_offset,
            end_offset=turn.end_offset,
            messages=len(turn.accumulator.messages),
        ) as span:
            async with self.locks.hold(
                state.session_id, acquire_timeout=COMMIT_LOCK_TIMEOUT
            ):
                run = await self.conversation_manager.record_external_run(
                    conversation,
                    run_id=run_id,
                    messages=turn.accumulator.messages,
                    name=self.agent_tentacle_id,
                    model_name=turn.accumulator.model_name,
                    context_window=turn.accumulator.context_window,
                    context_used=turn.accumulator.context_used,
                    permission_mode=turn.permission_mode,
                    cwd=Path(turn.cwd) if turn.cwd else None,
                    native_session_id=tail.agent_id,
                    source=turn.source,
                    start_offset=turn.start_offset,
                    end_offset=turn.end_offset,
                    last_line_uuid=turn.last_line_uuid,
                    parent_run_id=turn.prompt_id,
                )
                span.set_attribute("committed", run is not None)
                if run is None:
                    return
                tail.recorded.add(run_id)
                if state.replay or tail.offset <= tail.catchup_end:
                    state.replay_dirty = True
                else:
                    self.thread_manager.publish_subagent(
                        state.sender.user_id,
                        conversation,
                        status="cancelled" if interrupted else "completed",
                    )
                if tail.compactions_pending:
                    await self.conversation_manager.record_native_memberships(
                        conversation, state.session_id
                    )
                    tail.compactions_pending = False
                logger.info(
                    "session %s: subagent %s turn %s synced — %d messages, bytes %d-%d",
                    state.session_id,
                    tail.agent_id,
                    turn.prompt_id,
                    len(turn.accumulator.messages),
                    turn.start_offset,
                    turn.end_offset,
                )

    async def close_subagent_turns(self, state: TailState) -> None:
        """Commit every child's trailing open turn — the subagent counterpart of the
        final `close_turn`, at a session-ending drain (`finish_remote`)."""
        for tail in state.subagents.values():
            await self.close_subagent_turn(state, tail)
