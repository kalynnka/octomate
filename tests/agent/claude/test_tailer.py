"""UoW-A — the transcript tailer: assemble a native session's turns from streamed
lines, recording an `ExternalAgentRun` per turn (with its byte range) and pushing
live events, resumed from the committed offsets so a reconnect costs no dup or loss.
The stream is the only assembler — the server never opens a transcript file."""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from time import monotonic
from unittest.mock import AsyncMock, Mock

import anyio
import pytest
from anyio.abc import ObjectSendStream
from pydantic import ByteSize, JsonValue
from pydantic_ai.messages import (
    EnqueuedMessagesEvent,
    ModelRequest,
    UserPromptPart,
)
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.database import async_session
from octomate.events import (
    AgentMessageEvent,
    RunEndedEvent,
    SubagentSettledEvent,
    SubagentStartedEvent,
    SystemMessageEvent,
    TodoSnapshotEvent,
    to_wire,
)
from octomate.nerve import Impulse, Nerve, ThreadTopic, UserTopic
from octomate.schemas.annotations import MessageAgent
from octomate.schemas.events import MessageEvent
from octomate.schemas.files import File
from octomate.schemas.messages import ModelResponse
from octomate.schemas.runs import ExternalAgentRun
from octomate.schemas.segments import StoredFileData, TextSegment
from octomate.schemas.thread import MessageBinding, ThreadKey
from octomate.schemas.user import UserProfile
from octomate.tentacles.locks import SessionLocks
from octomate.types.json import JsonObject
from tentacles.claude import tailer as tailer_mod
from tentacles.claude.hooks import ClaudeHookInput
from tentacles.claude.ingest import ClaudeHookIngest
from tentacles.claude.tailer import ClaudeTranscriptTailer, TailState
from tentacles.claude.todos import ClaudeChecklist
from tests.support.managers import a_conversation_manager, a_loaded_thread
from tests.support.nerve import held, publish_transcript
from tests.support.users import a_user, an_owned_profile

SENDER = UserProfile(channel_user_id="lu", name="lu")

SESSION_ID = "sess-tail"
SESSION_KEY = ThreadKey(
    channel_tentacle_id="claude", chat_type="thread", chat_id=SESSION_ID
)
SESSION_ADDRESS = SESSION_KEY.address(SENDER.channel_user_id)

# The transcript in the *client's* namespace: a label the server records, never opens.
CLIENT_PATH = Path("/laptop/.claude/projects/-repo") / f"{SESSION_ID}.jsonl"


@pytest.fixture(autouse=True)
async def _db(in_memory_engine: AsyncEngine) -> None:
    return


def prompt_record(prompt_id: str, text: str, second: int) -> JsonObject:
    return {
        "type": "user",
        "isSidechain": False,
        "userType": "external",
        "cwd": "/repo",
        "sessionId": SESSION_ID,
        "version": "2.1.0",
        "gitBranch": "main",
        "parentUuid": None,
        "entrypoint": "cli",
        "promptSource": "cli",
        "promptId": prompt_id,
        "uuid": f"u-{prompt_id}",
        "timestamp": f"2026-07-09T10:00:{second:02d}.000Z",
        "message": {"role": "user", "content": [{"type": "text", "text": text}]},
    }


def assistant_record(uid: str, second: int, content: list[JsonValue]) -> JsonObject:
    return {
        "type": "assistant",
        "isSidechain": False,
        "userType": "external",
        "cwd": "/repo",
        "sessionId": SESSION_ID,
        "version": "2.1.0",
        "gitBranch": "main",
        "parentUuid": f"u-{uid}",
        "entrypoint": "cli",
        "uuid": uid,
        "timestamp": f"2026-07-09T10:00:{second:02d}.000Z",
        "message": {
            "id": f"msg-{uid}",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-4-8",
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 12, "output_tokens": 7},
            "content": content,
        },
    }


def tool_call_record(uid: str, second: int) -> JsonObject:
    return assistant_record(
        uid,
        second,
        [
            {"type": "thinking", "thinking": "hmm", "signature": "sig"},
            {"type": "tool_use", "id": "toolu-1", "name": "Bash", "input": {"c": "ls"}},
        ],
    )


def tool_result_record(prompt_id: str, uid: str, second: int) -> JsonObject:
    return {
        "type": "user",
        "isSidechain": False,
        "userType": "external",
        "cwd": "/repo",
        "sessionId": SESSION_ID,
        "version": "2.1.0",
        "gitBranch": "main",
        "parentUuid": uid,
        "entrypoint": "cli",
        "promptId": prompt_id,
        "uuid": f"tr-{uid}",
        "timestamp": f"2026-07-09T10:00:{second:02d}.000Z",
        "message": {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "toolu-1", "content": "file.py"}
            ],
        },
    }


def line_bytes(record: JsonObject) -> bytes:
    return (json.dumps(record) + "\n").encode()


def total_bytes(records: list[JsonObject]) -> int:
    return sum(len(line_bytes(record)) for record in records)


TURN_ONE = [
    prompt_record("p1", "list the files", 1),
    tool_call_record("a1", 2),
    tool_result_record("p1", "a1", 3),
    assistant_record("a2", 4, [{"type": "text", "text": "Done."}]),
]
TURN_TWO = [
    prompt_record("p2", "now commit", 6),
    assistant_record("a3", 7, [{"type": "text", "text": "Committed."}]),
]


async def feed_records(
    tailer: ClaudeTranscriptTailer,
    state: TailState,
    records: list[JsonObject],
    *,
    agent_id: str | None = None,
    start: int = 0,
) -> int:
    """Feed records as the stream client frames them — complete lines with the byte
    range each occupies in its own file — returning the offset past the last one."""
    offset = start
    for record in records:
        raw = line_bytes(record)
        end = offset + len(raw)
        await publish_transcript(
            state, tailer.feed_remote(state, agent_id, raw[:-1].decode(), offset, end)
        )
        offset = end
    return offset


async def stream_in(
    tailer: ClaudeTranscriptTailer,
    nerve: Nerve,
    records: list[JsonObject],
    *,
    sub: list[JsonObject] | None = None,
) -> TailState:
    """One clean stream round: attach, feed the session's lines (and a child's, keyed
    by agent id), then the drain's `eof` — `finish_remote` commits and detaches."""
    async with nerve.publish(SESSION_ADDRESS) as impulses:
        state, _ = await tailer.attach_remote(
            SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses
        )
        await feed_records(tailer, state, records)
        if sub is not None:
            await feed_records(tailer, state, sub, agent_id=AGENT_ID)
        for event in await tailer.finish_remote(state):
            if (wire := to_wire(event)) is not None:
                await impulses.send(Impulse(wire, state.address, replay=state.replay))
        return state


async def runs_of(octomate: Octomate) -> list[ExternalAgentRun]:
    thread = await octomate.threads.ensure(SESSION_KEY, native=True)
    conversation = await octomate.conversations.ensure(
        thread.id, agent_tentacle_id="claude"
    )
    runs = [run for run in conversation.runs if isinstance(run, ExternalAgentRun)]
    return sorted(runs, key=lambda run: run.start_offset or 0)


async def test_records_runs_with_byte_ranges() -> None:
    octomate = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )

    await stream_in(tailer, octomate.nerves.events, TURN_ONE + TURN_TWO)

    runs = await runs_of(octomate)
    assert [run.id for run in runs] == ["p1", "p2"]

    p1, p2 = runs
    for run in runs:
        assert run.context_window == 1_000_000
        last = run.messages[-1]
        assert isinstance(last, ModelResponse)
        assert run.context_used == last.usage.input_tokens == 12
    assert p1.source == "cli"  # the transcript entrypoint
    assert p1.last_line_uuid == "a2"  # last line folded into turn one
    # Contiguous, gapless byte ranges over the file: p1 ends where p2 begins.
    assert p1.start_offset == 0
    assert p1.end_offset == p2.start_offset
    assert p2.end_offset == total_bytes(TURN_ONE + TURN_TWO)

    kinds = [type(message).__name__ for message in p1.messages]
    assert kinds == ["ModelRequest", "ModelResponse", "ModelRequest", "ModelResponse"]


async def test_manual_session_title_wins_across_turns_and_reconnects() -> None:
    app = Octomate()
    _, tailer = wired(app)
    generated: JsonObject = {
        "type": "ai-title",
        "sessionId": SESSION_ID,
        "aiTitle": "Generated",
    }
    manual: JsonObject = {
        "type": "custom-title",
        "sessionId": SESSION_ID,
        "customTitle": "  我的标题  ",
    }
    records = [generated, *TURN_ONE, manual, generated, *TURN_TWO]
    await stream_in(tailer, app.nerves.events, records)
    thread = await a_loaded_thread(app.threads, SESSION_KEY)
    assert thread.title == "我的标题"
    assert (await tailer.ensure_session(SESSION_ID)).name == "我的标题"

    async with app.nerves.events.publish(SESSION_ADDRESS) as impulses:
        state, _ = await tailer.attach_remote(
            SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses
        )
        assert state.offset == total_bytes(records)
        await feed_records(tailer, state, [generated], start=state.offset)
        assert (await tailer.ensure_session(SESSION_ID)).name == "我的标题"
        await feed_records(
            tailer, state, [{**manual, "customTitle": "Renamed"}], start=state.offset
        )
        await tailer.finish_remote(state)
    assert (await a_loaded_thread(app.threads, SESSION_KEY)).title == "Renamed"
    assert (await tailer.ensure_session(SESSION_ID)).name == "Renamed"


async def test_ignored_titles_do_not_block_generated_title_revisions() -> None:
    app = Octomate()
    _, tailer = wired(app)
    await stream_in(
        tailer,
        app.nerves.events,
        [
            {"type": "ai-title", "sessionId": SESSION_ID, "aiTitle": "First"},
            {"type": "custom-title", "sessionId": SESSION_ID, "customTitle": "  "},
            {"type": "custom-title", "sessionId": "other", "customTitle": "Unrelated"},
            {"type": "ai-title", "sessionId": SESSION_ID, "aiTitle": "Updated"},
            {"type": "ai-title", "sessionId": "other", "aiTitle": "Unrelated"},
        ],
    )
    assert (await a_loaded_thread(app.threads, SESSION_KEY)).title == "Updated"
    assert (await tailer.ensure_session(SESSION_ID)).name == "Updated"


@pytest.mark.parametrize("reconnect", [False, True])
async def test_cost_state_fills_only_unreported_turn_usage(reconnect: bool) -> None:
    octomate = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )
    baseline: JsonObject = {
        "type": "cost-state",
        "sessionId": SESSION_ID,
        "modelUsage": {
            "claude-opus-4-8": {
                "inputTokens": 120,
                "outputTokens": 70,
                "cacheReadInputTokens": 40,
                "cacheCreationInputTokens": 8,
            }
        },
    }
    current: JsonObject = {
        **baseline,
        "modelUsage": {
            "claude-opus-4-8": {
                "inputTokens": 140,
                "outputTokens": 77,
                "cacheReadInputTokens": 50,
                "cacheCreationInputTokens": 14,
            }
        },
    }
    reply = assistant_record("a3", 7, [{"type": "text", "text": "Committed."}])
    message = reply["message"]
    assert isinstance(message, dict)
    message["usage"] = {"input_tokens": 0, "output_tokens": 0}
    records = [baseline, TURN_TWO[0], reply, current]
    if reconnect:
        await stream_in(tailer, octomate.nerves.events, [*TURN_ONE, baseline])
        async with octomate.nerves.events.publish(SESSION_ADDRESS) as impulses:
            state, _ = await tailer.attach_remote(
                SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses
            )
            assert state.offset == total_bytes(TURN_ONE)
            await feed_records(tailer, state, records, start=state.offset)
            await tailer.finish_remote(state)
    else:
        await stream_in(tailer, octomate.nerves.events, [*TURN_ONE, *records])

    first, second = await runs_of(octomate)
    original, restored = first.messages[-1], second.messages[-1]
    assert isinstance(original, ModelResponse)
    assert isinstance(restored, ModelResponse)
    assert original.usage.input_tokens == 12
    assert restored.usage.input_tokens == 36
    assert restored.usage.output_tokens == 7
    assert restored.usage.cache_read_tokens == 10
    assert restored.usage.cache_write_tokens == 6


async def test_a_burst_assembled_turn_reads_back_in_transcript_order() -> None:
    """The persisted message order is the run relationship's `ModelMessage.id` — ids
    are uuid7, minted in fold order, so id order must equal transcript order even
    when a backfill assembles a whole turn's messages inside one millisecond. This
    is the ingest stream's ordering guarantee: every reader, including the future
    live UI stream, consumes it as-is rather than re-sorting by clock."""
    octomate = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )
    await stream_in(
        tailer, octomate.nerves.events, TURN_ONE + TURN_TWO
    )  # one catch-up burst

    runs = await runs_of(octomate)
    assert len(runs) == 2
    for run in runs:
        ids = [message.id for message in run.messages]
        assert ids == sorted(ids)
        assert len(set(ids)) == len(ids)  # sorted and distinct: strictly increasing
        stamps = [m.timestamp for m in run.messages if m.timestamp is not None]
        assert stamps == sorted(stamps)  # the clocks tell the same story


def test_uuid7_stays_monotonic_inside_a_burst() -> None:
    """`AgentRun.messages` orders by `ModelMessage.id`, and that only equals
    creation order because `uuid_utils`' uuid7 stays monotonic within one
    millisecond (a shared-counter property of the generator). Pinned so a library
    bump that loses it fails loudly instead of silently shuffling burst-assembled
    turns."""
    ids = [uuid7() for _ in range(50_000)]
    assert all(a < b for a, b in pairwise(ids))


async def test_the_posture_a_session_runs_under_is_read_off_its_transcript(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    """Every prompt line names the mode that turn ran under, so a ⇧⇥ in the client
    reaches Octomate on the operator's next message. Observed, never set — nothing here
    can change a running session, and the console shows it read-only.

    A mode this build does not model is left alone rather than stored: the column is
    validated on read, so an unknown one would take the conversation out of circulation.
    """
    opening = [prompt_record("p1", "list the files", 1) | {"permissionMode": "plan"}]
    switched = prompt_record("p2", "now commit", 6) | {"permissionMode": "acceptEdits"}
    unmodelled = prompt_record("p3", "and push", 8) | {"permissionMode": "hyperdrive"}
    octomate = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )

    async def posture() -> str | None:
        thread = await octomate.threads.ensure(SESSION_KEY, native=True)
        conversation = await octomate.conversations.ensure(
            thread.id, agent_tentacle_id="claude"
        )
        return conversation.permission_mode

    await stream_in(tailer, octomate.nerves.events, opening)
    assert await posture() == "plan"

    state, offsets = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses=tail_impulses
    )
    assert state.conversation is not None
    await feed_records(
        tailer, state, [switched, unmodelled], start=offsets[state.conversation.id]
    )
    await tailer.finish_remote(state)
    assert await posture() == "acceptEdits"
    assert [run.permission_mode for run in await runs_of(octomate)] == [
        "plan",
        "acceptEdits",
        "hyperdrive",
    ]


async def test_mid_turn_prompt_keeps_its_transcript_position_and_ledger_identity() -> (
    None
):
    octomate = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )
    steering = prompt_record("p1", "also check tests", 0)
    del steering["promptSource"]
    steering["uuid"] = "steering-p1"
    records = [
        prompt_record("p1", "inspect files", 1),
        assistant_record("first", 2, [{"type": "text", "text": "First reply"}]),
        steering,
        assistant_record("last", 3, [{"type": "text", "text": "Final reply"}]),
    ]
    async with octomate.nerves.events.subscribe(ThreadTopic(SESSION_KEY)) as live:
        await stream_in(tailer, octomate.nerves.events, records)
        events = [impulse.event for impulse in held(live)]
    assert [event.event_kind for event in events] == [
        "run_started",
        "enqueued_messages",
        "part_start",
        "part_end",
        "enqueued_messages",
        "part_start",
        "part_end",
        "run_result",
        "run_ended",
    ]
    [run] = await runs_of(octomate)
    assert [message.message_text for message in run.messages] == [
        "inspect files",
        "First reply",
        "also check tests",
        "Final reply",
    ]
    thread = await a_loaded_thread(octomate.threads, SESSION_KEY)
    prompts = sorted(
        (row for row in thread.messages if row.direction == "inbound"),
        key=lambda row: row.id,
    )
    delivered = [event for event in events if isinstance(event, EnqueuedMessagesEvent)]
    assert [str(row.id) for row in prompts] == [event.enqueue_id for event in delivered]
    async with async_session() as session:
        bindings = await session.list(MessageBinding, limit=None, order_bys=[])
    sources = {
        binding.thread_message_id: binding.model_message_id
        for binding in bindings
        if binding.kind == "request_source"
    }
    assert [sources[row.id] for row in prompts] == [
        run.messages[0].id,
        run.messages[2].id,
    ]
    async with octomate.nerves.events.subscribe(ThreadTopic(SESSION_KEY)) as live:
        await stream_in(tailer, octomate.nerves.events, records)
        assert held(live) == []
    thread = await a_loaded_thread(octomate.threads, SESSION_KEY)
    assert len(thread.messages) == 3


async def test_partial_task_update_recovers_the_confirmed_list_across_turns() -> None:
    octomate = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )
    create = assistant_record(
        "create",
        2,
        [
            {
                "type": "tool_use",
                "id": "toolu-1",
                "name": "TaskCreate",
                "input": {"subject": "Build", "activeForm": "Building"},
            }
        ],
    )
    created = tool_result_record("p1", "create", 3)
    created["toolUseResult"] = {"task": {"id": "42", "subject": "Build"}}
    update = assistant_record(
        "update",
        7,
        [
            {
                "type": "tool_use",
                "id": "toolu-1",
                "name": "TaskUpdate",
                "input": {"taskId": "42", "status": "in_progress"},
            }
        ],
    )
    updated = tool_result_record("p2", "update", 8)
    updated["toolUseResult"] = {
        "success": True,
        "taskId": "42",
        "updatedFields": ["status"],
    }
    async with octomate.nerves.events.subscribe(ThreadTopic(SESSION_KEY)) as live:
        state = await stream_in(
            tailer,
            octomate.nerves.events,
            [
                prompt_record("p1", "go", 1),
                create,
                created,
                prompt_record("p2", "continue", 6),
                update,
                updated,
            ],
        )
        snapshots = [
            i.event for i in held(live) if isinstance(i.event, TodoSnapshotEvent)
        ]
    first, second = snapshots
    assert state.conversation is not None
    assert first.conversation_id == second.conversation_id == state.conversation.id
    assert first.items[0].ref == "42"
    assert first.items[0].active_form == "Building"
    assert second.items == (
        first.items[0].model_copy(update={"status": "in_progress"}),
    )
    restored = await ClaudeChecklist.load(octomate.conversations, state.conversation.id)
    assert restored.snapshot == second


async def test_streams_live_events_to_a_consumer() -> None:
    octomate = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )

    async with octomate.nerves.events.subscribe(ThreadTopic(SESSION_KEY)) as live:
        await stream_in(tailer, octomate.nerves.events, TURN_ONE, sub=SUB_TURN_ONE)
        impulses = held(live)
        opening = impulses[1].event
        assert opening.event_kind == "enqueued_messages"
        assert isinstance(opening, EnqueuedMessagesEvent)
        request = opening.messages[0]
        assert isinstance(request, ModelRequest)
        assert isinstance(request.parts[0], UserPromptPart)
        assert request.parts[0].content == "list the files"
        assert [impulse.event.event_kind for impulse in impulses] == [
            "run_started",
            "enqueued_messages",
            "part_start",
            "part_end",
            "function_tool_call",
            "function_tool_result",
            "part_start",
            "part_end",
            "run_result",
            "run_ended",
        ]
        assert all(
            impulse.address == SESSION_KEY.address(SENDER.channel_user_id)
            for impulse in impulses
        )
        assert all(impulse.origin == SESSION_KEY for impulse in impulses)
        ended = impulses[-1].event
        assert isinstance(ended, RunEndedEvent)
        thread = await a_loaded_thread(octomate.threads, SESSION_KEY)
        assert opening.enqueue_id == next(
            str(message.id)
            for message in thread.messages
            if message.direction == "inbound"
        )
        assert ended.thread_message_id in [message.id for message in thread.messages]
        assert not octomate.active_reflexes
        await stream_in(tailer, octomate.nerves.events, TURN_ONE)
        assert held(live) == []


async def test_an_interrupted_turn_ends_cancelled_and_the_system_says_so() -> None:
    """Claude writes an interruption as a user line and fires no `Stop`. The line
    ends the turn where it stands, cancelled, and its ledger row is the system's:
    nobody typed it."""
    interrupted = tool_result_record("p1", "interrupt", 4)
    interrupted["message"] = {
        "role": "user",
        "content": [
            {"type": "text", "text": "[Request interrupted by user for tool use]"}
        ],
    }
    records = [*TURN_ONE[:3], interrupted]
    octomate = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )

    async with octomate.nerves.events.subscribe(ThreadTopic(SESSION_KEY)) as live:
        async with octomate.nerves.events.publish(SESSION_ADDRESS) as impulses:
            state, _ = await tailer.attach_remote(
                SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses
            )
            await feed_records(tailer, state, records)
            tailer.detach_remote(state)
        events = [impulse.event for impulse in held(live)]

    # Committed by the line itself: no next prompt, no drain.
    [run] = await runs_of(octomate)
    assert run.end_offset == total_bytes(records)
    ended = events[-1]
    assert isinstance(ended, RunEndedEvent)
    assert ended.outcome == "cancelled"
    # Only the person's prompt is announced as theirs; the mark is the system's.
    assert [event.event_kind for event in events].count("enqueued_messages") == 1
    [noted] = [event for event in events if isinstance(event, SystemMessageEvent)]
    assert noted.text == "[Request interrupted by user for tool use]"
    thread = await a_loaded_thread(octomate.threads, SESSION_KEY)
    rows = [message for message in thread.messages if message.direction == "inbound"]
    assert [(message.actor_kind, message.message_text) for message in rows] == [
        ("human", "list the files"),
        ("system", "[Request interrupted by user for tool use]"),
    ]
    assert noted.message_id == rows[1].id


async def test_another_agents_message_opens_a_turn_as_that_agents() -> None:
    """A subagent's hand-back reaches the session as a prompt line nobody typed:
    it is published as that agent's message and kept as an agent's row."""
    handback = prompt_record("p2", "Another Claude session sent a message: …", 6)
    handback["promptSource"] = "system"
    handback["origin"] = {
        "kind": "peer",
        "from": AGENT_ID,
        "name": "general-purpose",
        "body": "[Subagent hand-back] The report follows:\n  two findings",
        "handbackReportText": "two findings",
    }
    answer = assistant_record("a3", 7, [{"type": "text", "text": "Noted."}])
    octomate = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )

    async with octomate.nerves.events.subscribe(ThreadTopic(SESSION_KEY)) as live:
        await stream_in(tailer, octomate.nerves.events, [*TURN_ONE, handback, answer])
        events = [impulse.event for impulse in held(live)]

    [said] = [event for event in events if isinstance(event, AgentMessageEvent)]
    assert said.agent == MessageAgent(id=AGENT_ID, name="general-purpose")
    assert said.text == "two findings"
    # Only the person's prompt is announced as theirs.
    assert [event.event_kind for event in events].count("enqueued_messages") == 1
    thread = await a_loaded_thread(octomate.threads, SESSION_KEY)
    rows = [message for message in thread.messages if message.direction == "inbound"]
    assert [
        (message.actor_kind, message.agent_tentacle_id, message.message_text)
        for message in rows
    ] == [("human", None, "list the files"), ("agent", "claude", "two findings")]
    assert said.message_id == rows[1].id


@pytest.mark.parametrize(
    ("file_limit", "encoded_limit", "count_limit"),
    [(3, 8, 3), (4, 4, 3), (3, 8, 2)],
    ids=["decoded", "encoded", "count"],
)
async def test_native_prompt_checks_count_before_individual_sizes(
    file_limit: int,
    encoded_limit: int,
    count_limit: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = Octomate()
    app.config.files.max_file_size = ByteSize(file_limit)
    app.config.files.max_message_size = ByteSize(encoded_limit)
    app.config.files.max_files_per_message = count_limit
    decode = Mock(wraps=base64.b64decode)
    monkeypatch.setattr(base64, "b64decode", decode)
    sender = an_owned_profile("claude", "lu", user=await a_user())
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=app.conversations,
        files=app.files,
        threads=app.threads,
        users=app.users,
    )
    opening = prompt_record("first", "", 1)
    opening["message"] = {
        "role": "user",
        "content": [
            {"type": "text", "text": "inspect"},
            {
                "type": "document",
                "title": "report.pdf",
                "source": {
                    "type": "base64",
                    "media_type": "application/pdf",
                    "data": "YWJjZA==",
                },
            },
            {
                "type": "image",
                "source": {"type": "base64", "media_type": "image/png", "data": "YWJj"},
            },
            {
                "type": "image",
                "source": {"type": "base64", "media_type": "image/png", "data": "ZGVm"},
            },
        ],
    }
    async with app.nerves.events.publish(SESSION_ADDRESS) as impulses:
        state, _ = await tailer.attach_remote(
            SESSION_ID, CLIENT_PATH, sender, SESSION_ADDRESS, impulses
        )
        await feed_records(
            tailer,
            state,
            [opening, assistant_record("a", 2, [{"type": "text", "text": "done"}])],
        )
        await tailer.finish_remote(state)
    thread = await a_loaded_thread(app.threads, SESSION_KEY)
    inbound, reply = thread.messages
    assert inbound.message_text == "inspect"
    assert reply.message_text == "done"
    text = inbound.segments[0]
    assert isinstance(text, TextSegment)
    assert "annotations" in text.data
    if count_limit == 2:
        decode.assert_not_called()
        assert len(inbound.segments) == 1
        [notice] = text.data["annotations"].references
        assert notice.path == "3 attachments"
        assert notice.note == "Attachment count limit exceeded."
        return
    assert [call.args[0] for call in decode.call_args_list] == ["YWJj", "ZGVm"]
    assert [ref.path for ref in text.data["annotations"].references] == ["report.pdf"]
    ids = [
        segment.data.file_id
        for segment in inbound.segments
        if isinstance(segment.data, StoredFileData)
    ]
    assert [await app.files.read(id_, owner_id=sender.user_id) for id_ in ids] == [
        b"abc",
        b"def",
    ]


async def test_native_media_in_opening_steering_and_queued_prompts() -> None:
    app = Octomate()
    owner = await a_user()
    sender = an_owned_profile("claude", "lu", user=owner)
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=app.conversations,
        files=app.files,
        threads=app.threads,
        users=app.users,
    )
    image: JsonObject = {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": "YQ=="},
    }
    document: JsonObject = {
        "type": "document",
        "title": "/laptop/report.pdf",
        "source": {"type": "base64", "media_type": "application/pdf", "data": "Yg=="},
    }
    video: JsonObject = {
        "type": "video",
        "name": "clip.mp4",
        "source": {"type": "base64", "media_type": "video/mp4", "data": "Yw=="},
    }
    opening = prompt_record("first", "", 1)
    opening["message"] = {
        "role": "user",
        "content": [
            image,
            {"type": "text", "text": "inspect"},
            {"type": "tool_result", "content": [image]},
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": "image/png",
                    "data": "!invalid",
                },
            },
        ],
    }
    steering = prompt_record("first", "", 2)
    del steering["promptSource"]
    steering["uuid"] = "steer"
    steering["message"] = {"role": "user", "content": [document]}
    queued: JsonObject = {
        **assistant_record("queued", 3, []),
        "type": "attachment",
        "attachment": {
            "type": "queued_command",
            "origin": {"kind": "human"},
            "prompt": [image, document, video, {"type": "text", "text": "compare"}],
        },
    }
    context: JsonObject = {**steering, "uuid": "injected", "isMeta": True}
    records = [
        opening,
        steering,
        context,
        queued,
        assistant_record("a", 4, [{"type": "text", "text": "done"}]),
    ]
    async with app.nerves.events.publish(SESSION_ADDRESS) as impulses:
        for batch in (records[:-1], records):
            state, _ = await tailer.attach_remote(
                SESSION_ID, CLIENT_PATH, sender, SESSION_ADDRESS, impulses
            )
            await feed_records(tailer, state, batch)
            if batch is records:
                await tailer.finish_remote(state)
            else:
                tailer.detach_remote(state)
    thread = await a_loaded_thread(app.threads, SESSION_KEY)
    rows = [row for row in thread.messages if row.direction == "inbound"]
    assert [row.message_text for row in rows] == [
        "inspect",
        None,
        "compare",
    ]
    ids = [
        [
            part.data.file_id
            for part in row.segments
            if isinstance(part.data, StoredFileData)
        ]
        for row in rows
    ]
    assert list(map(len, ids)) == [1, 1, 3]
    async with async_session() as session:
        assert len(await session.list(File)) == 5
    image_id, pdf_id, video_id = ids[-1]
    assert await app.files.read(video_id, owner_id=owner.id) == b"c"
    assert await app.files.read(image_id, owner_id=owner.id) == b"a"
    assert await app.files.read(pdf_id, owner_id=owner.id) == b"b"
    assert (await app.files.get(pdf_id, owner_id=owner.id)).name == "report.pdf"


async def test_a_handback_queued_into_the_turn_is_that_agents_message() -> None:
    """A foreground subagent's hand-back reaches its parent while the turn runs:
    Claude queues it as an attachment, not a prompt line. It is still that agent's
    message, inside the same run."""
    queued: JsonObject = {
        **assistant_record("queued", 3, []),
        "type": "attachment",
        "attachment": {
            "type": "queued_command",
            "commandMode": "prompt",
            "prompt": f'<agent-message from="{AGENT_ID}">\n…\n</agent-message>',
            "origin": {
                "kind": "peer",
                "from": AGENT_ID,
                "name": "general-purpose",
                "body": "[Subagent hand-back] The report follows:\n  two findings",
                "handbackReportText": "two findings",
            },
        },
    }
    del queued["message"]
    # Context the harness attaches is not anyone's message.
    context: JsonObject = {**queued, "uuid": "context", "attachment": {"type": "date"}}
    octomate = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )

    async with octomate.nerves.events.subscribe(ThreadTopic(SESSION_KEY)) as live:
        await stream_in(
            tailer,
            octomate.nerves.events,
            [*TURN_ONE[:-1], context, queued, TURN_ONE[-1]],
        )
        events = [impulse.event for impulse in held(live)]

    [said] = [event for event in events if isinstance(event, AgentMessageEvent)]
    assert said.agent == MessageAgent(id=AGENT_ID, name="general-purpose")
    assert said.text == "two findings"
    thread = await a_loaded_thread(octomate.threads, SESSION_KEY)
    rows = [message for message in thread.messages if message.direction == "inbound"]
    assert [(message.actor_kind, message.message_text) for message in rows] == [
        ("human", "list the files"),
        ("agent", "two findings"),
    ]
    assert said.message_id == rows[1].id
    assert [run.id for run in await runs_of(octomate)] == ["p1"]


async def test_no_consumer_still_records_every_run() -> None:
    octomate = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )

    # Nobody subscribes to the nerve; the durable sink must still finish.
    await stream_in(tailer, octomate.nerves.events, TURN_ONE + TURN_TWO)

    assert [run.id for run in await runs_of(octomate)] == ["p1", "p2"]


async def test_malformed_line_does_not_stall_ingest(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    octomate = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )
    state, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses=tail_impulses
    )

    # Splice a garbage (unparseable) line in right after turn one's prompt — the
    # client ships every framed line, parseable or not.
    offset = await feed_records(tailer, state, TURN_ONE[:1])
    garbage = '{"type": "assistant", "broken'
    end = offset + len(garbage.encode()) + 1
    await publish_transcript(
        state, tailer.feed_remote(state, None, garbage, offset, end)
    )
    await feed_records(tailer, state, TURN_ONE[1:] + TURN_TWO, start=end)
    await tailer.finish_remote(state)

    # The bad line is skipped, the offsets advance past it, and both turns record.
    assert [run.id for run in await runs_of(octomate)] == ["p1", "p2"]


async def test_restreaming_committed_bytes_is_idempotent() -> None:
    octomate = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )

    await stream_in(tailer, octomate.nerves.events, TURN_ONE + TURN_TWO)
    # A client that lost its place re-streams the whole file from zero: every turn
    # is already recorded, so re-reading its bytes commits nothing new.
    await stream_in(tailer, octomate.nerves.events, TURN_ONE + TURN_TWO)

    assert [run.id for run in await runs_of(octomate)] == ["p1", "p2"]


def stop_summary_record(parent: str, second: int) -> JsonObject:
    """The line Claude writes once a turn's `Stop` hooks have run — here with
    Octomate's own hook refused, as when the server restarts through the stop."""
    return {
        "type": "system",
        "subtype": "stop_hook_summary",
        "isSidechain": False,
        "userType": "external",
        "cwd": "/repo",
        "sessionId": SESSION_ID,
        "version": "2.1.0",
        "gitBranch": "main",
        "parentUuid": parent,
        "entrypoint": "cli",
        "uuid": f"s-{parent}",
        "timestamp": f"2026-07-09T10:00:{second:02d}.000Z",
        "level": "suggestion",
        "hookCount": 1,
        "hookInfos": [{"command": "emit.py --path /hooks/claude", "durationMs": 453}],
        "hookErrors": ["octomate: hook delivery failed: Connection refused"],
        "hookAdditionalContext": [],
        "preventedContinuation": False,
        "stopReason": "",
        "hasOutput": True,
    }


async def test_a_turn_commits_on_its_stop_summary_without_the_hook(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    """A turn whose `Stop` hook never arrived still ends where the transcript says it
    did, not at the next prompt — so a teleport in between carries it."""
    octomate = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )
    state, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses=tail_impulses
    )

    await feed_records(tailer, state, [*TURN_ONE, stop_summary_record("a2", 5)])

    [run] = await runs_of(octomate)
    assert (run.id, run.last_line_uuid) == ("p1", "a2")
    assert run.end_offset == total_bytes(TURN_ONE)
    # No eof: the connection dies, and the next one resumes past the committed turn.
    tailer.detach_remote(state)
    _, offsets = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses=tail_impulses
    )
    assert state.conversation is not None
    assert offsets[state.conversation.id] == total_bytes(TURN_ONE)


def wired(octomate: Octomate) -> tuple[ClaudeHookIngest, ClaudeTranscriptTailer]:
    """The ingest + tailer as the tentacle wires them: sharing one per-session lock
    registry so hook ledger writes and tailer run commits serialize."""
    locks = SessionLocks()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
        locks=locks,
    )
    return ClaudeHookIngest(
        tailer,
        locks,
        conversations=octomate.conversations,
        threads=octomate.threads,
    ), tailer


def hook_event(
    name: str, prompt_id: str | None = None, transcript: Path | None = None, **body: str
) -> ClaudeHookInput:
    return ClaudeHookInput.model_validate(
        {
            "hook_event_name": name,
            "session_id": SESSION_ID,
            **({"prompt_id": prompt_id} if prompt_id is not None else {}),
            **({"transcript_path": str(transcript)} if transcript is not None else {}),
            **body,
        }
    )


async def test_full_lifecycle_records_runs_and_binds_the_ledger() -> None:
    octomate = Octomate()
    ingest, tailer = wired(octomate)

    # The hooks reserve turn identities before the transcript arrives.
    await ingest.handle(
        hook_event("UserPromptSubmit", "p1", CLIENT_PATH, prompt="list the files"),
    )
    await ingest.handle(hook_event("Stop", "p1", last_assistant_message="Done."))
    await ingest.handle(
        hook_event("UserPromptSubmit", "p2", CLIENT_PATH, prompt="now commit")
    )
    await ingest.handle(hook_event("Stop", "p2", last_assistant_message="Committed."))
    # The stream creates the full timeline and ledger.
    await stream_in(tailer, octomate.nerves.events, TURN_ONE + TURN_TWO)
    await ingest.handle(
        hook_event("SessionEnd", transcript=CLIENT_PATH, reason="other")
    )

    # Both turns recorded as external runs.
    assert [run.id for run in await runs_of(octomate)] == ["p1", "p2"]

    # The transcript supplied the human ledger for both turns.
    thread = await a_loaded_thread(octomate.threads, SESSION_KEY)
    ledger = {(m.direction, m.platform_message_id) for m in thread.messages}
    assert {("inbound", "p1"), ("outbound", "p1")} <= ledger
    assert {("inbound", "p2"), ("outbound", "p2")} <= ledger

    # And the tailer bound those rows to their runs.
    async with async_session() as session:
        bindings = await session.list(MessageBinding, limit=None, order_bys=[])
    assert sorted({binding.kind for binding in bindings}) == [
        "assistant_reply",
        "request_source",
    ]
    assert {binding.run_id for binding in bindings} == {"p1", "p2"}


async def test_late_hooks_skip_the_recorded_turn_messages(
    in_memory_engine: AsyncEngine,
) -> None:
    octomate = Octomate()
    ingest, tailer = wired(octomate)
    await stream_in(tailer, octomate.nerves.events, TURN_ONE)

    queries = Mock()
    event.listen(in_memory_engine.sync_engine, "before_cursor_execute", queries)
    try:
        await ingest.handle(hook_event("UserPromptSubmit", "p1", CLIENT_PATH))
        await ingest.handle(hook_event("Stop", "p1"))
    finally:
        event.remove(in_memory_engine.sync_engine, "before_cursor_execute", queries)
    assert all("model_messages" not in call.args[2] for call in queries.call_args_list)
    [run] = await runs_of(octomate)
    assert run.id == "p1"
    assert len(run.messages) == 4


async def test_the_tailer_fills_the_hooks_empty_run() -> None:
    """The transcript fills the reserved run without a competing hook message."""
    octomate = Octomate()
    ingest, tailer = wired(octomate)

    await ingest.handle(
        hook_event("UserPromptSubmit", "p1", CLIENT_PATH, prompt="list the files"),
    )
    await ingest.handle(hook_event("Stop", "p1", last_assistant_message="Done."))

    # Before transcript arrival the reserved run has no messages or byte range.
    [sketch] = await runs_of(octomate)
    assert sketch.id == "p1"
    assert list(sketch.messages) == []
    assert sketch.end_offset is None

    await stream_in(tailer, octomate.nerves.events, TURN_ONE)

    # Closed: still one run, now carrying the tool round-trip the hooks never saw.
    [run] = await runs_of(octomate)
    assert run.id == "p1"
    assert run.end_offset is not None
    assert [message.kind for message in run.messages] == [
        "request",  # the prompt
        "response",  # the tool call
        "request",  # its result
        "response",  # "Done."
    ]


async def test_a_commit_that_cannot_be_made_propagates_rather_than_skips(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    """A turn that cannot commit must fail the stream. Skipping it and feeding on
    would let p2 commit with a higher `end_offset`, pushing the resume mark past
    p1's bytes and stranding p1 where no re-stream could reach it."""
    octomate = Octomate()
    locks = SessionLocks()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
        locks=locks,
    )
    state, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses=tail_impulses
    )
    offset = await feed_records(tailer, state, TURN_ONE)

    async with locks.hold(SESSION_ID):  # a wedged holder the commit can't get past
        original = tailer_mod.COMMIT_LOCK_TIMEOUT
        tailer_mod.COMMIT_LOCK_TIMEOUT = 0.05
        try:
            with pytest.raises(TimeoutError):
                # p2's prompt line closes p1, whose commit cannot take the lock.
                await feed_records(tailer, state, TURN_TWO[:1], start=offset)
        finally:
            tailer_mod.COMMIT_LOCK_TIMEOUT = original
    tailer.detach_remote(state)

    assert await runs_of(octomate) == []  # p2 did not commit over p1's failure
    # The resume mark still points at p1's bytes; a re-stream lands both turns.
    await stream_in(tailer, octomate.nerves.events, TURN_ONE + TURN_TWO)
    assert [run.id for run in await runs_of(octomate)] == ["p1", "p2"]


async def test_shutdown_drops_every_registration(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    octomate = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )
    await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses=tail_impulses
    )

    await tailer.shutdown()

    assert tailer.sessions == {}


def sidechain_record(uid: str, second: int) -> JsonObject:
    """A sub-agent's assistant line — must never land in the parent timeline."""
    record = assistant_record(
        uid, second, [{"type": "text", "text": "subagent chatter"}]
    )
    record["isSidechain"] = True
    return record


def hook(prompt_id: str, **body: str) -> ClaudeHookInput:
    return ClaudeHookInput.model_validate(
        {
            "hook_event_name": "x",
            "session_id": SESSION_ID,
            "prompt_id": prompt_id,
            **body,
        }
    )


async def test_a_streamed_session_reconstructs_full_fidelity() -> None:
    octomate = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )

    await stream_in(
        tailer,
        octomate.nerves.events,
        [*TURN_ONE, sidechain_record("side", 5), *TURN_TWO],
    )

    first = (await runs_of(octomate))[0]
    assert first.id == "p1"
    assert first.native_session_id == SESSION_ID
    assert first.source == "cli"
    assert first.model_name == "claude-opus-4-8"
    assert first.permission_mode is None
    kinds = [type(message).__name__ for message in first.messages]
    assert kinds == ["ModelRequest", "ModelResponse", "ModelRequest", "ModelResponse"]

    response = first.messages[1]
    assert isinstance(response, ModelResponse)
    part_kinds = [type(part).__name__ for part in response.parts]
    assert "ThinkingPart" in part_kinds
    assert "ToolCallPart" in part_kinds
    assert response.model_name == "claude-opus-4-8"
    assert response.usage.output_tokens == 7
    assert first.started_at is not None

    # The sub-agent line is excluded from the rebuilt timeline.
    thread = await octomate.threads.ensure(SESSION_KEY, native=True)
    conversation = await octomate.conversations.ensure(
        thread.id, agent_tentacle_id="claude"
    )
    texts = json.dumps(
        [
            message.message_text
            for message in (await a_conversation_manager().history(conversation.id))
        ]
    )
    assert "subagent chatter" not in texts


async def test_a_streamed_session_creates_the_human_ledger() -> None:
    octomate = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )

    # No hooks ever ran, so the commit creates the ledger from the transcript.
    await stream_in(tailer, octomate.nerves.events, TURN_ONE + TURN_TWO)

    thread = await a_loaded_thread(octomate.threads, SESSION_KEY)
    ledger = [(m.direction, m.platform_message_id) for m in thread.messages]
    assert ledger == [
        ("inbound", "p1"),
        ("outbound", "p1"),
        ("inbound", "p2"),
        ("outbound", "p2"),
    ]
    async with async_session() as session:
        bindings = await session.list(MessageBinding, limit=None, order_bys=[])
    assert sorted({binding.kind for binding in bindings}) == [
        "assistant_reply",
        "request_source",
    ]


async def test_the_commit_reuses_live_ledger_rows() -> None:
    octomate = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )

    # A row written by an older hook installation must still be reused.
    await octomate.threads.ensure(SESSION_KEY, native=True)
    await octomate.threads.record_inbounds(
        [
            MessageEvent(
                tentacle_id="claude",
                message_id="p1",
                chat_id=SESSION_ID,
                chat_type="thread",
                user_id=SENDER.channel_user_id,
                sender=SENDER,
                segments=[TextSegment(data={"text": "list the files"})],
            )
        ]
    )

    await stream_in(tailer, octomate.nerves.events, TURN_ONE + TURN_TWO)

    thread = await a_loaded_thread(octomate.threads, SESSION_KEY)
    inbound_p1 = [
        m
        for m in thread.messages
        if m.platform_message_id == "p1" and m.direction == "inbound"
    ]
    assert len(inbound_p1) == 1  # bound the existing row, did not duplicate it


async def test_session_end_with_no_stream_is_a_noop() -> None:
    """No stream ever covered this session, so `SessionEnd` has nothing to finalize. The server does not read the path the hook
    names; a backfill is a by-hand `octomate claude tail` run."""
    octomate = Octomate()
    ingest, tailer = wired(octomate)

    await ingest.handle(
        hook_event("SessionEnd", transcript=CLIENT_PATH, reason="other")
    )

    assert await runs_of(octomate) == []
    assert tailer.sessions == {}


async def test_a_backfilled_row_is_dated_by_the_transcript_not_the_replay() -> None:
    """A session Octomate only saw after the fact: no hook wrote its ledger, so the
    commit creates those rows itself from the transcript.

    Such a row is history, and the transcript records when the turn really happened —
    `2026-07-09`, days before this replay. Dating it `now` would be a lie the ledger
    keeps, so the transcript's clock is what a backfilled row carries.
    """
    octomate = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )

    await stream_in(tailer, octomate.nerves.events, TURN_ONE)

    thread = await a_loaded_thread(octomate.threads, SESSION_KEY)
    dated = {message.direction: message.happened_at for message in thread.messages}
    assert dated  # the commit did write the ledger

    # The prompt line says 10:00:01, the final assistant line 10:00:04.
    assert dated["inbound"] == datetime(2026, 7, 9, 10, 0, 1, tzinfo=UTC)
    assert dated["outbound"] == datetime(2026, 7, 9, 10, 0, 4, tzinfo=UTC)


async def test_commit_redates_the_hooks_ledger_to_the_transcript_clock() -> None:
    """A row the hooks wrote live is stamped at receipt — a beat after Claude wrote
    the line it describes. The commit re-dates the reused rows to the transcript's
    clock, the same one the run is dated by, so the run's cards can never sort above
    the prompt that caused them."""
    octomate = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )
    thread = await octomate.threads.ensure(SESSION_KEY, native=True)
    await octomate.threads.record_inbounds(
        [
            MessageEvent(
                tentacle_id="claude",
                message_id="p1",
                chat_id=SESSION_ID,
                chat_type="thread",
                user_id=SENDER.channel_user_id,
                sender=SENDER,
                segments=[TextSegment(data={"text": "list the files"})],
            )
        ]
    )
    await octomate.threads.record_outbound(
        thread,
        agent_tentacle_id="claude",
        segments=[TextSegment(data={"text": "Done."})],
        sender=SENDER,
        platform_message_id="p1",
    )
    await stream_in(tailer, octomate.nerves.events, TURN_ONE)

    (p1,) = await runs_of(octomate)
    thread = await a_loaded_thread(octomate.threads, SESSION_KEY)
    dated = {message.direction: message.happened_at for message in thread.messages}
    assert dated["inbound"] == datetime(2026, 7, 9, 10, 0, 1, tzinfo=UTC)
    assert dated["inbound"] == p1.started_at  # one clock: prompt row == run start
    assert dated["outbound"] == datetime(2026, 7, 9, 10, 0, 4, tzinfo=UTC)


AGENT_ID = "abc123def"


def agent_spawn_records(prompt_id: str, second: int) -> list[JsonObject]:
    """The parent-side trace of spawning a subagent: the `Agent` tool call and its
    tool-result line, whose `toolUseResult.agentId` names the child."""
    call = assistant_record(
        f"spawn-{prompt_id}",
        second,
        [
            {
                "type": "tool_use",
                "id": f"toolu-agent-{AGENT_ID}",
                "name": "Agent",
                "input": {"description": "audit", "prompt": "audit the repo"},
            }
        ],
    )
    result = tool_result_record(prompt_id, f"spawn-{prompt_id}", second + 1)
    result["message"] = {
        "role": "user",
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": f"toolu-agent-{AGENT_ID}",
                "content": "launched",
            }
        ],
    }
    result["toolUseResult"] = {
        "isAsync": True,
        "status": "async_launched",
        "agentId": AGENT_ID,
    }
    return [call, result]


def sub_user_record(
    prompt_id: str,
    uid: str,
    second: int,
    content: str | list[JsonValue],
) -> JsonObject:
    return {
        "type": "user",
        "isSidechain": True,
        "userType": "external",
        "cwd": "/repo",
        "sessionId": SESSION_ID,
        "version": "2.1.211",
        "gitBranch": "main",
        "parentUuid": None,
        "entrypoint": "cli",
        "promptId": prompt_id,
        "agentId": AGENT_ID,
        "uuid": uid,
        "timestamp": f"2026-07-09T10:01:{second:02d}.000Z",
        "message": {"role": "user", "content": content},
    }


def sub_assistant_record(uid: str, second: int, content: list[JsonValue]) -> JsonObject:
    record = assistant_record(uid, second, content)
    record["isSidechain"] = True
    return record


SUB_TURN_ONE = [
    sub_user_record("p1", "s-u1", 1, [{"type": "text", "text": "audit the repo"}]),
    sub_assistant_record(
        "s-a1",
        2,
        [{"type": "tool_use", "id": "toolu-s1", "name": "Bash", "input": {"c": "ls"}}],
    ),
    sub_user_record(
        "p1",
        "s-u2",
        3,
        [{"type": "tool_result", "tool_use_id": "toolu-s1", "content": "src tests"}],
    ),
    sub_assistant_record("s-a2", 4, [{"type": "text", "text": "two findings"}]),
]
# A resumed subagent's second turn: driven by parent turn p2, and — as measured on
# real transcripts — opening on a tool-result line, not a prompt.
SUB_TURN_TWO = [
    sub_user_record(
        "p2",
        "s-u3",
        6,
        [{"type": "tool_result", "tool_use_id": "toolu-s1", "content": "resumed"}],
    ),
    sub_assistant_record("s-a3", 7, [{"type": "text", "text": "tests are fine"}]),
]


async def subagent_runs_of(octomate: Octomate) -> list[ExternalAgentRun]:
    thread = await octomate.threads.ensure(SESSION_KEY, native=True)
    parent = await octomate.conversations.ensure(thread.id, agent_tentacle_id="claude")
    child = await octomate.conversations.ensure(
        thread.id,
        agent_tentacle_id="claude",
        subagent_id=AGENT_ID,
        parent_conversation_id=parent.id,
    )
    runs = [run for run in child.runs if isinstance(run, ExternalAgentRun)]
    return sorted(runs, key=lambda run: run.start_offset or 0)


async def test_child_events_reach_only_the_owner_and_skip_replayed_turns() -> None:
    app = Octomate()
    owner = await a_user()
    sender = an_owned_profile("claude", "lu", user=owner)
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=app.conversations,
        files=app.files,
        threads=app.threads,
        users=app.users,
    )
    nerve = app.nerves.events
    async with (
        nerve.subscribe(UserTopic(owner.id)) as events,
        nerve.subscribe(UserTopic(uuid7())) as other,
        nerve.publish(SESSION_ADDRESS) as impulses,
    ):
        for _ in range(2):
            state, _ = await tailer.attach_remote(
                SESSION_ID, CLIENT_PATH, sender, SESSION_ADDRESS, impulses
            )
            await feed_records(tailer, state, SUB_TURN_ONE, agent_id=AGENT_ID)
            await tailer.finish_remote(state)
        started, settled = [impulse.event for impulse in held(events)]
        assert not held(other)
    assert isinstance(started, SubagentStartedEvent)
    assert isinstance(settled, SubagentSettledEvent)
    assert started.conversation is not None
    assert started.conversation.subagent_id == AGENT_ID
    assert started.conversation == settled.conversation
    assert settled.status == "completed"
    assert not settled.response


async def test_parent_names_an_already_settled_child() -> None:
    app = Octomate()
    owner = await a_user()
    sender = an_owned_profile("claude", "lu", user=owner)
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=app.conversations,
        files=app.files,
        threads=app.threads,
        users=app.users,
    )
    nerve = app.nerves.events
    async with (
        nerve.publish(SESSION_ADDRESS) as impulses,
        nerve.subscribe(UserTopic(owner.id)) as events,
    ):
        state, _ = await tailer.attach_remote(
            SESSION_ID, CLIENT_PATH, sender, SESSION_ADDRESS, impulses
        )
        await feed_records(tailer, state, SUB_TURN_ONE, agent_id=AGENT_ID)
        await tailer.close_subagent_turns(state)
        await feed_records(tailer, state, [TURN_ONE[0], *agent_spawn_records("p1", 2)])
        await tailer.finish_remote(state)
        updates = [
            impulse.event.conversation
            for impulse in held(events)
            if isinstance(impulse.event, SubagentSettledEvent)
        ]
    assert updates[-1] is not None
    assert updates[-1].name == "audit"


async def test_a_subagent_transcript_becomes_a_child_run() -> None:
    """The subagent's own file is ingested as a child run in its own conversation:
    linked to the parent turn (parent_run_id) and the spawning call
    (parent_tool_call_id), keyed so it can never collide with the parent run, and
    absent from the human ledger — a subagent has no prompt or answer of its own."""
    turn_one = [TURN_ONE[0], *agent_spawn_records("p1", 2), TURN_ONE[3]]
    octomate = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )

    await stream_in(
        tailer, octomate.nerves.events, turn_one + TURN_TWO, sub=SUB_TURN_ONE
    )

    # The parent's own turns are untouched by the child's presence.
    assert [run.id for run in await runs_of(octomate)] == ["p1", "p2"]

    [child_run] = await subagent_runs_of(octomate)
    assert child_run.context_window == 1_000_000
    assert child_run.id == f"{AGENT_ID}:p1"
    assert child_run.parent_run_id == "p1"
    assert child_run.parent_tool_call_id == f"toolu-agent-{AGENT_ID}"
    assert child_run.native_session_id == AGENT_ID
    assert child_run.start_offset == 0
    assert child_run.end_offset == total_bytes(SUB_TURN_ONE)
    kinds = [type(message).__name__ for message in child_run.messages]
    assert kinds == ["ModelRequest", "ModelResponse", "ModelRequest", "ModelResponse"]

    # The child conversation names its parent; the ledger never mentions the child.
    thread = await a_loaded_thread(octomate.threads, SESSION_KEY)
    parent = await octomate.conversations.ensure(thread.id, agent_tentacle_id="claude")
    child = await octomate.conversations.ensure(
        thread.id,
        agent_tentacle_id="claude",
        subagent_id=AGENT_ID,
        parent_conversation_id=parent.id,
    )
    assert child.parent_conversation_id == parent.id
    assert child.name == "audit"
    assert all(
        message.platform_message_id != child_run.id for message in thread.messages
    )
    # And the child's timeline never leaks into the parent conversation's history.
    assert all(
        "audit the repo" != message.message_text
        for message in (await a_conversation_manager().history(parent.id))
    )


async def test_a_resumed_subagent_adds_a_second_run_to_one_conversation() -> None:
    """4 of 93 measured subagent transcripts carry more than one promptId: the
    subagent was resumed by a later parent turn and kept its history. One child
    conversation, one run per parent turn — and the second turn opens on a
    tool-result line, which must still open it."""
    turn_one = [TURN_ONE[0], *agent_spawn_records("p1", 2), TURN_ONE[3]]
    octomate = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )

    await stream_in(
        tailer,
        octomate.nerves.events,
        turn_one + TURN_TWO,
        sub=SUB_TURN_ONE + SUB_TURN_TWO,
    )

    first, second = await subagent_runs_of(octomate)
    assert first.id == f"{AGENT_ID}:p1"
    assert second.id == f"{AGENT_ID}:p2"
    assert (first.parent_run_id, second.parent_run_id) == ("p1", "p2")
    # Contiguous child byte ranges: the resumed turn starts where the first ended.
    assert first.end_offset == second.start_offset
    assert second.messages, "a tool-result opener still yields a timeline"


async def test_a_result_stays_with_its_call_when_the_parent_moved_on() -> None:
    """A background child works on while its parent takes the next prompt, and the
    results it writes then carry that prompt's id. A result still belongs to the
    turn that made the call: one run, linked to the spawning call."""
    late = sub_user_record(
        "p2",
        "s-u2",
        3,
        [{"type": "tool_result", "tool_use_id": "toolu-s1", "content": "src tests"}],
    )
    late["sourceToolAssistantUUID"] = "s-a1"
    sub = [*SUB_TURN_ONE[:2], late, SUB_TURN_ONE[3]]
    turn_one = [TURN_ONE[0], *agent_spawn_records("p1", 2), TURN_ONE[3]]
    octomate = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )

    await stream_in(tailer, octomate.nerves.events, turn_one + TURN_TWO, sub=sub)

    [run] = await subagent_runs_of(octomate)
    assert run.id == f"{AGENT_ID}:p1"
    assert run.parent_tool_call_id == f"toolu-agent-{AGENT_ID}"
    assert run.end_offset == sum(len(line_bytes(record)) for record in sub)


async def test_a_restreamed_turn_announces_the_subagents_it_already_knows() -> None:
    """A reconnect re-streams the unfinished turn, and a reader redraws it from
    those events. The hooks that announced a child fired on the first connection,
    so the turn says it again where it reaches the spawning call."""
    unfinished = [TURN_ONE[0], *agent_spawn_records("p1", 2)]
    octomate = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )

    async def connect() -> list[tuple[str, str]]:
        async with (
            octomate.nerves.events.subscribe(ThreadTopic(SESSION_KEY)) as live,
            octomate.nerves.events.publish(SESSION_ADDRESS) as impulses,
        ):
            state, _ = await tailer.attach_remote(
                SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses
            )
            await feed_records(tailer, state, unfinished)
            tailer.detach_remote(state)
            return [
                (event.event_kind, event.invocation_id)
                for event in (impulse.event for impulse in held(live))
                if isinstance(event, SubagentStartedEvent | SubagentSettledEvent)
            ]

    # The first connection learns of the child as it goes; its hooks announce it.
    assert await connect() == []
    assert await connect() == [
        ("subagent_started", AGENT_ID),
        ("subagent_settled", AGENT_ID),
    ]
    # One its hooks still report as working is not settled.
    tailer.working_subagents[SESSION_ID] = [AGENT_ID]
    assert await connect() == [("subagent_started", AGENT_ID)]


async def test_restreaming_a_session_reproduces_the_same_subagent_tree(
    in_memory_engine: AsyncEngine,
) -> None:
    turn_one = [TURN_ONE[0], *agent_spawn_records("p1", 2), TURN_ONE[3]]
    octomate = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )

    await stream_in(tailer, octomate.nerves.events, turn_one, sub=SUB_TURN_ONE)
    before = [(run.id, run.end_offset) for run in await subagent_runs_of(octomate)]

    # The committed ranges suffice to skip both transcripts on reconnect.
    queries = Mock()
    event.listen(in_memory_engine.sync_engine, "before_cursor_execute", queries)
    try:
        await stream_in(tailer, octomate.nerves.events, turn_one, sub=SUB_TURN_ONE)
    finally:
        event.remove(in_memory_engine.sync_engine, "before_cursor_execute", queries)
    assert all("model_messages" not in call.args[2] for call in queries.call_args_list)
    after = [(run.id, run.end_offset) for run in await subagent_runs_of(octomate)]
    assert before == after
    assert len(after) == 1


def subagent_hook(name: str, **body: JsonValue) -> ClaudeHookInput:
    return ClaudeHookInput.model_validate(
        {
            "hook_event_name": name,
            "session_id": SESSION_ID,
            "cwd": "/repo",
            "agent_id": AGENT_ID,
            "agent_type": "Explore",
            **body,
        }
    )


async def test_subagent_stop_commits_the_child_run_without_waiting(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    """The hooks are the child's live close signal: after SubagentStop the child run
    is durable — with its byte range and both parent links — while the stream stays
    attached and the parent's own turn is still open."""
    octomate = Octomate()
    ingest, tailer = wired(octomate)
    state, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses=tail_impulses
    )
    # Parent turn p1 is still in flight: prompt + spawn, no closing prompt after.
    await feed_records(tailer, state, [TURN_ONE[0], *agent_spawn_records("p1", 2)])
    await feed_records(tailer, state, SUB_TURN_ONE, agent_id=AGENT_ID)

    await ingest.handle(
        subagent_hook(
            "SubagentStart",
            transcript_path=str(CLIENT_PATH),
            prompt="audit the repo",
        ),
    )
    await ingest.handle(
        subagent_hook("SubagentStop", last_assistant_message="two findings")
    )

    [child_run] = await subagent_runs_of(octomate)
    assert child_run.id == f"{AGENT_ID}:p1"
    assert child_run.end_offset == total_bytes(SUB_TURN_ONE)
    assert child_run.parent_run_id == "p1"
    assert child_run.parent_tool_call_id == f"toolu-agent-{AGENT_ID}"
    # The parent session is still attached and its own turn has not been committed.
    assert tailer.sessions[SESSION_ID] is state
    assert [run.id for run in await runs_of(octomate)] == []
    tailer.detach_remote(state)


async def test_subagent_stop_names_the_answer_a_child_handed_back(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    """A child can hand its answer back through a tool call instead of ending on
    text. Claude's stop event then names no answer, so the one the child's
    transcript carries is what the settle reports."""
    handed_back = [
        SUB_TURN_ONE[0],
        sub_assistant_record(
            "s-h1",
            2,
            [
                {
                    "type": "tool_use",
                    "id": "toolu-h1",
                    "name": "SubagentHandback",
                    "input": {"message": "two findings"},
                }
            ],
        ),
        sub_user_record(
            "p1",
            "s-h2",
            3,
            [{"type": "tool_result", "tool_use_id": "toolu-h1", "content": "sent"}],
        ),
    ]
    octomate = Octomate()
    ingest, tailer = wired(octomate)
    state, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses=tail_impulses
    )
    await feed_records(tailer, state, [TURN_ONE[0], *agent_spawn_records("p1", 2)])
    await feed_records(tailer, state, handed_back, agent_id=AGENT_ID)

    stop = subagent_hook("SubagentStop")
    await ingest.handle(stop)

    settled = stop.subagent_activity
    assert isinstance(settled, SubagentSettledEvent)
    assert settled.response == "two findings"
    tailer.detach_remote(state)


async def test_parent_stop_keeps_streaming_a_background_child(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    octomate = Octomate()
    ingest, tailer = wired(octomate)
    state, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, tail_impulses
    )
    await feed_records(tailer, state, [TURN_ONE[0], *agent_spawn_records("p1", 2)])
    await ingest.handle(
        ClaudeHookInput.model_validate(
            {
                "hook_event_name": "Stop",
                "session_id": SESSION_ID,
                "prompt_id": "p1",
                "background_tasks": [
                    {"id": AGENT_ID, "type": "subagent", "status": "running"}
                ],
            }
        )
    )
    assert not state.stop_event.is_set()
    await feed_records(tailer, state, SUB_TURN_ONE, agent_id=AGENT_ID)
    await ingest.handle(
        subagent_hook("SubagentStop", last_assistant_message="two findings")
    )
    [child] = await subagent_runs_of(octomate)
    assert child.end_offset == total_bytes(SUB_TURN_ONE)
    tailer.detach_remote(state)


async def test_subagent_start_reserves_the_child_run_when_keyed(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    """With a prompt_id on the event, the child run exists from SubagentStart — a
    reservation the stream later fills under the same id."""
    octomate = Octomate()
    ingest, tailer = wired(octomate)

    await ingest.handle(
        subagent_hook(
            "SubagentStart",
            transcript_path=str(CLIENT_PATH),
            prompt_id="p1",
            prompt="audit the repo",
        ),
    )

    [sketch] = await subagent_runs_of(octomate)
    assert sketch.id == f"{AGENT_ID}:p1"
    assert sketch.end_offset is None  # provisional: no byte range yet
    assert sketch.parent_run_id == "p1"
    assert sketch.started_at is None
    assert list(sketch.messages) == []

    # The child's transcript fills the same run, now final.
    state, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses=tail_impulses
    )
    await feed_records(tailer, state, [TURN_ONE[0], *agent_spawn_records("p1", 2)])
    await feed_records(tailer, state, SUB_TURN_ONE, agent_id=AGENT_ID)
    await ingest.handle(
        subagent_hook("SubagentStop", last_assistant_message="two findings")
    )
    [child_run] = await subagent_runs_of(octomate)
    assert child_run.id == f"{AGENT_ID}:p1"
    assert child_run.end_offset == total_bytes(SUB_TURN_ONE)
    assert len(child_run.messages) == 4
    tailer.detach_remote(state)


async def test_an_event_carrying_agent_id_never_touches_the_parent_turn() -> None:
    """A subagent's own Stop (or any event fired inside one) carries the parent's
    session id; unguarded it would write the parent ledger and sketch the parent
    run with the child's answer."""
    octomate = Octomate()
    ingest, tailer = wired(octomate)

    await ingest.handle(
        ClaudeHookInput.model_validate(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": SESSION_ID,
                "prompt_id": "p9",
                "prompt": "child noise",
                "agent_id": AGENT_ID,
            }
        ),
    )
    await ingest.handle(
        ClaudeHookInput.model_validate(
            {
                "hook_event_name": "Stop",
                "session_id": SESSION_ID,
                "prompt_id": "p9",
                "last_assistant_message": "child answer",
                "agent_id": AGENT_ID,
            }
        ),
    )

    assert await octomate.threads.get(SESSION_KEY) is None
    assert tailer.sessions == {}


async def test_subagent_stop_with_no_stream_is_a_noop() -> None:
    """Nothing is streaming this session, so the stop has nothing to settle: the
    child stays absent until a tail streams its lines in. The server does not read
    the path the hook names."""
    octomate = Octomate()
    ingest, tailer = wired(octomate)

    await ingest.handle(
        subagent_hook(
            "SubagentStop",
            transcript_path=str(CLIENT_PATH),
            last_assistant_message="two findings",
        ),
    )

    assert await subagent_runs_of(octomate) == []
    assert tailer.sessions == {}


async def test_subagent_stop_waits_for_the_answer_line_to_land(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    """The final answer line races the synchronous SubagentStop hook (measured live:
    it usually loses). The event names the answer, so the stop waits until the
    stream yields it — without this, the committed child run is final and
    permanently missing its own conclusion."""
    octomate = Octomate()
    ingest, tailer = wired(octomate)
    state, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses=tail_impulses
    )
    await feed_records(tailer, state, [TURN_ONE[0], *agent_spawn_records("p1", 2)])
    # Everything except the final answer line has streamed when the hook fires.
    fed = await feed_records(tailer, state, SUB_TURN_ONE[:-1], agent_id=AGENT_ID)

    async def late_writer() -> None:
        await anyio.sleep(0.3)
        await feed_records(
            tailer, state, SUB_TURN_ONE[-1:], agent_id=AGENT_ID, start=fed
        )

    writer = asyncio.ensure_future(late_writer())
    await ingest.handle(
        subagent_hook("SubagentStop", last_assistant_message="two findings")
    )
    await writer

    [child_run] = await subagent_runs_of(octomate)
    assert child_run.end_offset == total_bytes(SUB_TURN_ONE)
    assert [type(m).__name__ for m in child_run.messages] == [
        "ModelRequest",
        "ModelResponse",
        "ModelRequest",
        "ModelResponse",
    ]
    tailer.detach_remote(state)


async def test_subagent_stop_never_hangs_on_an_answer_that_never_lands(
    monkeypatch: pytest.MonkeyPatch,
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    monkeypatch.setattr(tailer_mod, "SUBAGENT_SETTLE_TIMEOUT", 0.3)
    octomate = Octomate()
    ingest, tailer = wired(octomate)
    state, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses=tail_impulses
    )
    await feed_records(tailer, state, [TURN_ONE[0], *agent_spawn_records("p1", 2)])
    await feed_records(tailer, state, SUB_TURN_ONE[:-1], agent_id=AGENT_ID)

    await ingest.handle(
        subagent_hook("SubagentStop", last_assistant_message="words never written"),
    )

    # Bounded: it committed what actually streamed rather than waiting forever.
    [child_run] = await subagent_runs_of(octomate)
    assert child_run.end_offset == total_bytes(SUB_TURN_ONE[:-1])
    tailer.detach_remote(state)


async def test_a_diverging_announced_answer_settles_on_quiescence(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    """No contract promises the hook's last_assistant_message equals the
    transcript's text byte-for-byte (truncation, block joins). A divergence must
    cost a couple of poll beats, not the full timeout — and never the commit."""
    octomate = Octomate()
    ingest, tailer = wired(octomate)
    state, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses=tail_impulses
    )
    await feed_records(tailer, state, [TURN_ONE[0], *agent_spawn_records("p1", 2)])
    await feed_records(tailer, state, SUB_TURN_ONE, agent_id=AGENT_ID)  # complete

    started = monotonic()
    await ingest.handle(
        subagent_hook(
            "SubagentStop", last_assistant_message="two findings… [truncated]"
        ),
    )
    elapsed = monotonic() - started

    [child_run] = await subagent_runs_of(octomate)
    assert child_run.end_offset == total_bytes(SUB_TURN_ONE)
    # Quiescence (2 quiet polls ≈ 0.4s) settled it, not the 2s strict timeout.
    assert elapsed < 1.5
    tailer.detach_remote(state)


@pytest.mark.parametrize("fail_at", ["run", "ledger"])
async def test_failed_commit_never_publishes_run_ended(
    monkeypatch: pytest.MonkeyPatch, fail_at: str
) -> None:
    octomate = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )
    if fail_at == "run":
        monkeypatch.setattr(
            octomate.conversations,
            "record_external_run",
            AsyncMock(side_effect=RuntimeError("commit failed")),
        )
    else:
        monkeypatch.setattr(
            octomate.threads,
            "bind_native_run",
            AsyncMock(side_effect=RuntimeError("commit failed")),
        )
    async with octomate.nerves.events.subscribe(ThreadTopic(SESSION_KEY)) as live:
        with pytest.raises(RuntimeError, match="commit failed"):
            await stream_in(tailer, octomate.nerves.events, TURN_ONE)
        events = held(live)
        assert events[0].event.event_kind == "run_started"
        assert all(impulse.event.event_kind != "run_ended" for impulse in events)


async def test_an_unfinished_turn_publishes_its_start_again_on_reconnect() -> None:
    octomate = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )
    async with octomate.nerves.events.subscribe(ThreadTopic(SESSION_KEY)) as live:
        async with octomate.nerves.events.publish(SESSION_ADDRESS) as impulses:
            state, _ = await tailer.attach_remote(
                SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses
            )
            await feed_records(tailer, state, TURN_ONE)
            tailer.detach_remote(state)
        first = held(live)
        assert first[0].event.event_kind == "run_started"
        assert all(impulse.event.event_kind != "run_ended" for impulse in first)
        await stream_in(tailer, octomate.nerves.events, TURN_ONE)
        replay = held(live)
        assert replay[0].event.event_kind == "run_started"
        assert replay[-1].event.event_kind == "run_ended"


async def test_catchup_offset_keeps_native_history_and_resumes_activity() -> None:
    app = Octomate()
    tailer = ClaudeTranscriptTailer(
        agent_tentacle_id="claude",
        conversations=app.conversations,
        files=app.files,
        threads=app.threads,
        users=app.users,
    )
    async with app.nerves.events.subscribe(ThreadTopic(SESSION_KEY)) as live:
        async with app.nerves.events.publish(SESSION_ADDRESS) as publisher:
            state, _ = await tailer.attach_remote(
                SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, publisher
            )
            state.catchup_end = total_bytes(TURN_ONE)
            await feed_records(tailer, state, TURN_ONE)
        events = held(live)
        assert events
        assert all(impulse.replay for impulse in events[:-1])
        assert not events[-1].replay
        assert events[-1].event.event_kind == "run_activity_changed"
        assert state.catchup_end == 0
        tailer.detach_remote(state)
