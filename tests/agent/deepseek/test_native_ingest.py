from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from anyio.abc import ObjectSendStream
from pydantic import UUID7
from pydantic_ai.messages import ModelRequest, ModelResponse, UserPromptPart
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.events import RunEndedEvent, TodoSnapshotEvent
from octomate.nerve import Impulse, Nerve, ThreadTopic
from octomate.schemas.runs import ExternalAgentRun
from octomate.schemas.thread import ThreadKey
from octomate.schemas.user import UserProfile
from octomate.types.json import JsonObject, JsonValue
from tentacles.deepseek.hooks import DeepseekHookInput
from tentacles.deepseek.ingest import DeepseekHookIngest
from tentacles.deepseek.tailer import DeepseekEventTailer, TailState
from tentacles.deepseek.wire import HistoryEntry
from tests.support.managers import a_conversation_manager, a_loaded_thread, a_thread
from tests.support.nerve import held, publish_transcript

SENDER = UserProfile(channel_user_id="lu", name="lu")

SESSION_ID = "session-native-0001"
SESSION_ADDRESS = ThreadKey(
    channel_tentacle_id="deepseek", chat_type="thread", chat_id=SESSION_ID
).address(SENDER.channel_user_id)
BASE_TIME_MS = 1_786_899_000_000

# The log path in the *client's* namespace: a label the server records, never opens.
LOG_LABEL = Path(
    "/laptop/.dsh/sessions/--work-repo--/session-native-0001/session.jsonl"
)


@pytest.fixture(autouse=True)
async def db(in_memory_engine: AsyncEngine) -> None:
    return


def wired(octomate: Octomate) -> tuple[DeepseekHookIngest, DeepseekEventTailer]:
    tailer = DeepseekEventTailer(
        agent_tentacle_id="deepseek",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )
    ingest = DeepseekHookIngest(
        tailer, conversations=octomate.conversations, threads=octomate.threads
    )
    return ingest, tailer


def ev(seq: int, kind: str, data: JsonValue) -> JsonObject:
    return {"type": kind, "seq": seq, "time": BASE_TIME_MS + seq * 1000, "data": data}


def user_message(
    seq: int, text: str, *, kind: str = "user", rpc_id: str | None = None
) -> JsonObject:
    source: JsonObject = {"kind": kind}
    if rpc_id is not None:
        source["rpcId"] = rpc_id
    return ev(
        seq,
        "user/message",
        {
            "role": "user",
            "content": [{"type": "text", "text": text}],
            "source": source,
            "id": f"user-{seq}",
        },
    )


def turn_events(
    turn: int,
    base_seq: int,
    prompt: str,
    answer: str,
    *,
    reason: str = "completed",
    rpc_id: str | None = None,
) -> list[JsonObject]:
    # The log's real per-turn order: the turn opens first, then dsh splices the
    # inbox into the step — the prompt lands *inside* the turn.
    return [
        ev(base_seq, "turn/start", {"turn": turn}),
        user_message(base_seq + 1, prompt, rpc_id=rpc_id),
        ev(
            base_seq + 2,
            "assistant/message",
            {
                "turn": turn,
                "step": 1,
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": answer}],
                    "source": {
                        "kind": "model",
                        "provider": "deepseek-official",
                        "model": "deepseek-v4-flash",
                    },
                    "id": f"assistant-{turn}",
                },
                "usage": {"inputTokens": 10, "outputTokens": 5},
            },
        ),
        ev(base_seq + 3, "turn/end", {"turn": turn, "reason": {"kind": reason}}),
    ]


async def feed_events(
    tailer: DeepseekEventTailer, state: TailState, events: list[JsonObject]
) -> None:
    """Feed events as the stream client frames them — one history entry per
    line, seqs standing in for byte offsets."""
    for event in events:
        entry = HistoryEntry.model_validate({"event": event})
        await publish_transcript(state, tailer.feed_remote(state, entry))


async def stream_events(
    tailer: DeepseekEventTailer,
    nerve: Nerve,
    events: list[JsonObject],
    *,
    cwd: str = "/work/repo",
) -> dict[UUID7, int]:
    """One connection's life as the route drives it: attach, feed, detach —
    returning the welcome offsets the attach answered."""
    async with nerve.publish(SESSION_ADDRESS) as impulses:
        state, offsets = await tailer.attach_remote(
            SESSION_ID, LOG_LABEL, cwd, SENDER, SESSION_ADDRESS, impulses
        )
        await feed_events(tailer, state, events)
        tailer.detach_remote(state)
        return offsets


async def native_conversation(octomate: Octomate):
    thread = await octomate.threads.ensure(
        ThreadKey(
            channel_tentacle_id="deepseek", chat_type="thread", chat_id=SESSION_ID
        ),
        native=True,
    )
    return await octomate.conversations.ensure(thread.id, agent_tentacle_id="deepseek")


async def test_reported_capacity_survives_native_reconnect_and_route_change() -> None:
    octomate = Octomate()
    _, tailer = wired(octomate)
    context: JsonObject = {
        "provider": "deepseek-official",
        "model": "deepseek-v4-flash",
    }
    await stream_events(
        tailer,
        octomate.nerves.events,
        [
            ev(1, "request/context", {**context, "contextWindow": 1000000}),
            *turn_events(1, 2, "first", "one"),
        ],
    )
    await stream_events(
        tailer, octomate.nerves.events, turn_events(2, 6, "second", "two")
    )
    await stream_events(
        tailer,
        octomate.nerves.events,
        [ev(10, "request/context", context), *turn_events(3, 11, "third", "three")],
    )
    conversation = await native_conversation(octomate)
    assert [run.context_window for run in conversation.runs] == [1000000, 1000000, None]
    assert [run.context_used for run in conversation.runs] == [10, 10, 10]
    for run in conversation.runs:
        assert isinstance(run.messages[-1], ModelResponse)
        assert run.messages[-1].usage.input_tokens == run.context_used


async def test_task_writes_replace_the_checklist_and_reconnect_is_silent() -> None:
    octomate = Octomate()
    _, tailer = wired(octomate)
    tasks: JsonObject = {"todos": [{"content": "Check", "status": "in_progress"}]}
    opening, prompt, _, _ = turn_events(1, 0, "work", "ok")
    _, _, reply, end = turn_events(1, 6, "work", "ok")
    events = [
        opening,
        prompt,
        ev(2, "tool/call", {"name": "todo", "callId": "t", "arguments": "{}"}),
        ev(3, "todo/write", tasks),
        ev(4, "todo/write", tasks),
        ev(5, "todo/write", {"todos": [{"content": "bad"}]}),
        ev(6, "permission/preset", {"preset": "plan"}),
        ev(7, "todo/write", {"todos": []}),
        reply,
        end,
    ]
    async with octomate.nerves.events.subscribe(
        ThreadTopic(ThreadKey.model_validate(SESSION_ADDRESS))
    ) as live:
        await stream_events(tailer, octomate.nerves.events, events)
        await stream_events(tailer, octomate.nerves.events, events)
        snapshots = [
            i.event for i in held(live) if isinstance(i.event, TodoSnapshotEvent)
        ]
    conversation = await native_conversation(octomate)
    first, cleared = snapshots
    assert first.items[0].content == "Check"
    assert first.items[0].ref is None
    assert first.conversation_id == cleared.conversation_id == conversation.id
    assert cleared.items == ()
    [run] = conversation.runs
    saved = run.messages[-1].metadata
    assert saved is not None
    assert saved["todo_snapshot"] == cleared.model_dump(mode="json")


async def test_streamed_events_assemble_the_turn_and_its_ledger() -> None:
    octomate = Octomate()
    _, tailer = wired(octomate)

    offsets = await stream_events(
        tailer, octomate.nerves.events, turn_events(1, 0, "inspect it", "done")
    )

    conversation = await native_conversation(octomate)
    assert offsets == {conversation.id: 0}
    [run] = conversation.runs
    assert isinstance(run, ExternalAgentRun)
    assert run.id == f"{SESSION_ID}:1"
    assert run.start_offset == 0
    assert run.end_offset == 3
    assert run.source == "local"
    assert [message.message_text for message in run.messages] == ["inspect it", "done"]

    thread = await a_loaded_thread(
        octomate.threads,
        ThreadKey(
            channel_tentacle_id="deepseek", chat_type="thread", chat_id=SESSION_ID
        ),
    )
    directions = [
        (message.direction, message.message_text) for message in thread.messages
    ]
    assert directions == [("inbound", "inspect it"), ("outbound", "done")]


@pytest.mark.parametrize("position", ["before", "during", "after"])
async def test_native_titles_are_persisted_and_revised_outside_turns(
    position: str,
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    octomate = Octomate()
    _, tailer = wired(octomate)
    events = turn_events(1, 0, "inspect it", "done")
    title = ev(
        0,
        "session/title",
        {
            "title": " First name ",
            "messageSeqs": [] if position == "before" else [1],
            "source": {"kind": "user"}
            if position == "before"
            else {"kind": "provider", "provider": "test-title"},
        },
    )
    events.insert({"before": 0, "during": 2, "after": 4}[position], title)
    for seq, event in enumerate(events):
        event["seq"] = seq
    await stream_events(tailer, octomate.nerves.events, events)
    conversation = await native_conversation(octomate)
    assert conversation.name == "First name"
    assert len(conversation.runs) == 1
    thread = await octomate.threads.get(conversation.thread_id)
    assert thread is not None
    assert thread.title == "First name"

    state, _ = await tailer.attach_remote(
        SESSION_ID,
        LOG_LABEL,
        "/work/repo",
        SENDER,
        SESSION_ADDRESS,
        impulses=tail_impulses,
    )
    for seq, name in enumerate(
        ["修复会话名称", "修复会话名称", None, "", "  ", 42], start=5
    ):
        await feed_events(tailer, state, [ev(seq, "session/title", {"title": name})])
        stored = await octomate.conversations.get(conversation.id, with_runs=False)
        assert stored.name == "修复会话名称"
        thread = await octomate.threads.get(conversation.thread_id)
        assert thread is not None
        assert thread.title == "修复会话名称"
    tailer.detach_remote(state)
    conversation = await native_conversation(octomate)
    assert len(conversation.runs) == 1
    assert [message.message_text for message in conversation.runs[0].messages] == [
        "inspect it",
        "done",
    ]


async def test_injected_user_messages_stay_out_of_the_prompt_row() -> None:
    """dsh logs `agent-instructions` and `plugin` context as user-role
    messages inside the turn; the ledger's prompt is the human's words only —
    each human input stays at its own transcript position."""
    octomate = Octomate()
    _, tailer = wired(octomate)

    await stream_events(
        tailer,
        octomate.nerves.events,
        [
            ev(0, "turn/start", {"turn": 1}),
            user_message(1, "hi", rpc_id="rpc-1"),
            user_message(
                2,
                "<system-reminder>workspace rules</system-reminder>",
                kind="agent-instructions",
            ),
            user_message(3, "Current runtime context.", kind="plugin"),
            user_message(4, "also check the tests", rpc_id="rpc-2"),
            ev(
                5,
                "assistant/message",
                {
                    "turn": 1,
                    "step": 1,
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "done"}],
                        "source": {"kind": "model", "provider": "p", "model": "m"},
                        "id": "assistant-1",
                    },
                },
            ),
            ev(6, "turn/end", {"turn": 1, "reason": {"kind": "completed"}}),
        ],
    )

    conversation = await native_conversation(octomate)
    [run] = conversation.runs
    request = next(m for m in run.messages if isinstance(m, ModelRequest))
    part = request.parts[0]
    assert isinstance(part, UserPromptPart)
    assert part.content == "hi"
    assert run.source == "gateway"
    thread = await a_loaded_thread(
        octomate.threads,
        ThreadKey(
            channel_tentacle_id="deepseek", chat_type="thread", chat_id=SESSION_ID
        ),
    )
    inbound = [m.message_text for m in thread.messages if m.direction == "inbound"]
    assert inbound == ["hi", "also check the tests"]
    assert [message.message_text for message in run.messages] == [
        "hi",
        "also check the tests",
        "done",
    ]


async def test_a_reconnect_resumes_past_the_committed_floor(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    octomate = Octomate()
    _, tailer = wired(octomate)
    await stream_events(
        tailer, octomate.nerves.events, turn_events(1, 0, "first", "one")
    )

    # The next connect is told to resume at the seq after the committed turn;
    # re-feeding the same turn regardless commits nothing new.
    state, offsets = await tailer.attach_remote(
        SESSION_ID,
        LOG_LABEL,
        "/work/repo",
        SENDER,
        SESSION_ADDRESS,
        impulses=tail_impulses,
    )
    assert state.conversation is not None
    assert offsets == {state.conversation.id: 4}
    await feed_events(
        tailer,
        state,
        [*turn_events(1, 0, "first", "one"), *turn_events(2, 4, "second", "two")],
    )
    tailer.detach_remote(state)

    conversation = await native_conversation(octomate)
    assert sorted(run.id for run in conversation.runs) == [
        f"{SESSION_ID}:1",
        f"{SESSION_ID}:2",
    ]


async def test_an_open_turn_never_commits_at_a_connection_boundary() -> None:
    octomate = Octomate()
    _, tailer = wired(octomate)

    # turn/end never arrives: the tail dropped mid-turn.
    await stream_events(
        tailer, octomate.nerves.events, turn_events(1, 0, "hold", "partial")[:-1]
    )
    conversation = await native_conversation(octomate)
    assert conversation.runs == []

    # The next connect re-streams the turn whole and it lands.
    await stream_events(
        tailer, octomate.nerves.events, turn_events(1, 0, "hold", "partial")
    )
    conversation = await native_conversation(octomate)
    [run] = conversation.runs
    assert run.id == f"{SESSION_ID}:1"


async def test_runs_are_dated_by_the_log_not_the_replay() -> None:
    octomate = Octomate()
    _, tailer = wired(octomate)

    await stream_events(
        tailer, octomate.nerves.events, turn_events(1, 0, "when", "then")
    )

    conversation = await native_conversation(octomate)
    [run] = conversation.runs
    request = next(m for m in run.messages if isinstance(m, ModelRequest))
    response = next(m for m in run.messages if isinstance(m, ModelResponse))
    assert request.timestamp == datetime.fromtimestamp(
        (BASE_TIME_MS + 1000) / 1000, tz=UTC
    )
    assert response.timestamp == datetime.fromtimestamp(
        (BASE_TIME_MS + 2000) / 1000, tz=UTC
    )


async def test_a_gateway_prompt_marks_the_run_and_a_local_one_does_not() -> None:
    octomate = Octomate()
    _, tailer = wired(octomate)

    await stream_events(
        tailer,
        octomate.nerves.events,
        [
            *turn_events(1, 0, "typed locally", "one"),
            *turn_events(2, 4, "sent via api", "two", rpc_id="rpc-1"),
        ],
    )

    conversation = await native_conversation(octomate)
    sources = {run.id: run.source for run in conversation.runs}
    assert sources == {
        f"{SESSION_ID}:1": "local",
        f"{SESSION_ID}:2": "gateway",
    }


async def test_the_observed_permission_preset_lands_on_the_conversation() -> None:
    octomate = Octomate()
    _, tailer = wired(octomate)

    await stream_events(
        tailer,
        octomate.nerves.events,
        [
            ev(0, "permission/preset", {"preset": "danger-full-access"}),
            *turn_events(1, 1, "go", "gone"),
            ev(5, "permission/preset", {"preset": "workspace-write"}),
            *turn_events(2, 6, "again", "done"),
        ],
    )
    conversation = await native_conversation(octomate)
    assert conversation.permission_mode == "workspace-write"
    assert [run.permission_mode for run in conversation.runs] == [
        "danger-full-access",
        "workspace-write",
    ]
    assert all(run.model_name == "deepseek-v4-flash" for run in conversation.runs)


async def test_a_custom_preset_is_observed_and_stored() -> None:
    octomate = Octomate()
    _, tailer = wired(octomate)

    await stream_events(
        tailer,
        octomate.nerves.events,
        [
            ev(0, "permission/preset", {"preset": "read-only-audit"}),
            *turn_events(1, 1, "go", "gone"),
        ],
    )
    conversation = await native_conversation(octomate)
    assert conversation.permission_mode == "read-only-audit"
    assert conversation.runs[0].permission_mode == "read-only-audit"


async def test_a_preset_observed_inside_a_turn_is_recorded() -> None:
    octomate = Octomate()
    _, tailer = wired(octomate)
    events = turn_events(1, 1, "go", "done")
    events[0] = ev(0, "turn/start", {"turn": 1})
    events.insert(1, ev(1, "permission/preset", {"preset": "workspace-write"}))

    await stream_events(tailer, octomate.nerves.events, events)

    conversation = await native_conversation(octomate)
    assert conversation.permission_mode == "workspace-write"
    assert conversation.runs[0].permission_mode == "workspace-write"


async def test_hooks_and_stream_for_an_sdk_session_are_recorded_as_external() -> None:
    octomate = Octomate()
    ingest, tailer = wired(octomate)
    sdk_conversation = await octomate.conversations.ensure(
        await a_thread(), agent_tentacle_id="deepseek"
    )
    await octomate.conversations.record_agent_run(
        sdk_conversation,
        run_id="sdk-run",
        messages=[ModelRequest(parts=[UserPromptPart(content="SDK prompt")])],
        external_id=SESSION_ID,
    )

    await ingest.handle(
        DeepseekHookInput(
            hook_event_name="UserPromptSubmit",
            session_id=SESSION_ID,
            prompt="ingest this",
        )
    )
    await stream_events(
        tailer, octomate.nerves.events, turn_events(1, 0, "ingest this", "done")
    )

    external = await native_conversation(octomate)
    assert external.id != sdk_conversation.id
    assert all(isinstance(run, ExternalAgentRun) for run in external.runs)
    assert [
        message.message_text
        for message in (await a_conversation_manager().history(external.id))
    ] == [
        "ingest this",
        "done",
    ]
    sdk = await octomate.conversations.get(sdk_conversation.id)
    assert sdk is not None
    assert sdk.external_id == SESSION_ID
    assert [run.id for run in sdk.runs] == ["sdk-run"]
    assert [
        message.message_text
        for message in (await a_conversation_manager().history(sdk.id))
    ] == ["SDK prompt"]


async def test_a_prompt_hook_creates_the_session_skeleton() -> None:
    octomate = Octomate()
    ingest, _ = wired(octomate)

    await ingest.handle(
        DeepseekHookInput(
            hook_event_name="UserPromptSubmit",
            session_id=SESSION_ID,
            cwd="/work/repo",
            prompt="a new prompt",
        )
    )

    thread = await octomate.threads.ensure(
        ThreadKey(
            channel_tentacle_id="deepseek", chat_type="thread", chat_id=SESSION_ID
        ),
        native=True,
    )
    conversation = await octomate.conversations.ensure(
        thread.id, agent_tentacle_id="deepseek"
    )
    assert conversation.runs == []


async def test_a_stop_waits_for_the_stopped_turn_then_asks_the_drain(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    """dsh fires `Stop` before the turn's `turn/end` is even emitted, so the
    settle (running detached from the hook) must wait for the streamed close
    to commit before relaying the finalize."""
    octomate = Octomate()
    ingest, tailer = wired(octomate)
    state, _ = await tailer.attach_remote(
        SESSION_ID,
        LOG_LABEL,
        "/work/repo",
        SENDER,
        SESSION_ADDRESS,
        impulses=tail_impulses,
    )
    events = turn_events(1, 0, "stopping", "stopped")
    await feed_events(tailer, state, events[:-1])

    await ingest.handle(
        DeepseekHookInput(hook_event_name="Stop", session_id=SESSION_ID)
    )
    [settle] = ingest.tasks
    await asyncio.sleep(0)
    assert not state.stop_event.is_set()

    # The seam releases, dsh flushes the close, the stream ships it: the
    # commit pulses the settle and the finalize goes out.
    await feed_events(tailer, state, events[-1:])
    await asyncio.wait_for(settle, timeout=2)
    assert state.stop_event.is_set()

    conversation = await native_conversation(octomate)
    [run] = conversation.runs
    assert run.id == f"{SESSION_ID}:1"
    tailer.detach_remote(state)


async def test_a_stop_with_no_attached_stream_settles_nothing() -> None:
    octomate = Octomate()
    ingest, _ = wired(octomate)

    await ingest.handle(
        DeepseekHookInput(hook_event_name="Stop", session_id=SESSION_ID)
    )
    await asyncio.gather(*ingest.tasks)


async def test_live_turn_restarts_then_settles_and_committed_replay_is_silent() -> None:
    octomate = Octomate()
    _, tailer = wired(octomate)
    key = ThreadKey(
        channel_tentacle_id="deepseek", chat_type="thread", chat_id=SESSION_ID
    )
    records = turn_events(1, 0, "inspect it", "done")
    async with octomate.nerves.events.subscribe(ThreadTopic(key)) as live:
        await stream_events(tailer, octomate.nerves.events, records[:-1])
        first = held(live)
        assert first[0].event.event_kind == "run_started"
        assert all(impulse.event.event_kind != "run_ended" for impulse in first)
        thread = await a_loaded_thread(octomate.threads, key)
        assert [message.message_text for message in thread.messages] == ["inspect it"]
        await stream_events(tailer, octomate.nerves.events, records)
        impulses = held(live)
        assert [impulse.event.event_kind for impulse in impulses] == [
            "run_started",
            "enqueued_messages",
            "part_start",
            "part_end",
            "run_result",
            "run_ended",
        ]
        assert all(
            impulse.address == key.address(SENDER.channel_user_id)
            for impulse in impulses
        )
        assert all(
            impulse.origin == ThreadKey.model_validate(SESSION_ADDRESS)
            for impulse in impulses
        )
        ended = impulses[-1].event
        assert isinstance(ended, RunEndedEvent)
        thread = await a_loaded_thread(octomate.threads, key)
        [reply] = [
            message for message in thread.messages if message.direction == "outbound"
        ]
        assert ended.thread_message_id == reply.id
        assert not octomate.active_reflexes
        await stream_events(tailer, octomate.nerves.events, records)
        assert held(live) == []


@pytest.mark.parametrize("source", ["user", "user-question-reply"])
async def test_steering_keeps_its_transcript_position_despite_its_clock(
    source: str,
) -> None:
    octomate = Octomate()
    _, tailer = wired(octomate)
    records = turn_events(1, 0, "first ask", "first reply")[:-1]
    steering = user_message(3, "also check this", kind=source)
    steering["time"] = BASE_TIME_MS - 1000
    records.extend(
        [
            steering,
            turn_events(1, 2, "unused", "final reply")[2],
            ev(5, "turn/end", {"turn": 1, "reason": {"kind": "completed"}}),
        ]
    )
    await stream_events(tailer, octomate.nerves.events, records)
    conversation = await native_conversation(octomate)
    assert [
        message.message_text
        for message in (await a_conversation_manager().history(conversation.id))
    ] == [
        "first ask",
        "first reply",
        "also check this",
        "final reply",
    ]
    assert [
        message.id
        for message in (await a_conversation_manager().history(conversation.id))
    ] == sorted(
        message.id
        for message in (await a_conversation_manager().history(conversation.id))
    )


@pytest.mark.parametrize("fail_at", ["run", "ledger"])
async def test_failed_commit_never_publishes_run_ended(
    monkeypatch: pytest.MonkeyPatch, fail_at: str
) -> None:
    octomate = Octomate()
    _, tailer = wired(octomate)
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
    key = ThreadKey(
        channel_tentacle_id="deepseek", chat_type="thread", chat_id=SESSION_ID
    )
    async with octomate.nerves.events.subscribe(ThreadTopic(key)) as live:
        with pytest.raises(RuntimeError, match="commit failed"):
            await stream_events(
                tailer,
                octomate.nerves.events,
                turn_events(1, 0, "inspect it", "done"),
            )
        events = held(live)
        assert events[0].event.event_kind == "run_started"
        assert all(impulse.event.event_kind != "run_ended" for impulse in events)
