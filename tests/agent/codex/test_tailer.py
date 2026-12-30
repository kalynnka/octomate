from __future__ import annotations

from collections.abc import Iterable
from contextlib import aclosing
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import anyio
import pytest
from openai_codex.generated.v2_all import (
    AgentMessageDeltaNotification,
    CommandExecutionStatus,
    ItemCompletedNotification,
    ItemStartedNotification,
    ReasoningTextDeltaNotification,
    ThreadItem,
    TurnCompletedNotification,
    TurnPlanUpdatedNotification,
)
from pydantic_ai.messages import (
    EnqueuedMessagesEvent,
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    NativeToolCallPart,
    PartEndEvent,
    PartStartEvent,
    TextPart,
    ThinkingPart,
    ToolReturnPart,
)
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.database import async_session
from octomate.events import (
    RunEndedEvent,
    RunStartedEvent,
    StreamEvents,
    TodoSnapshotEvent,
    to_wire,
)
from octomate.nerve import Impulse, ThreadTopic
from octomate.schemas.compactions import ExternalCompaction
from octomate.schemas.runs import ExternalAgentRun
from octomate.schemas.thread import ThreadKey
from octomate.tentacles.checklist import NativeChecklist
from octomate.types.json import JsonObject, JsonValue
from tentacles.codex.adapter import CodexRunAccumulator
from tentacles.codex.hooks import CodexHookInput
from tentacles.codex.tailer import CodexTranscriptTailer, OpenTurn
from tentacles.codex.transcript import RolloutLine
from tests.agent.codex.test_adapter import command_item, notification
from tests.agent.codex.test_native_ingest import (
    ROLLOUT_LABEL,
    SENDER,
    SESSION_ADDRESS,
    SESSION_ID,
    TURN_ID,
    feed_records,
    wired,
    write_rollout,
)
from tests.agent.codex.test_native_ingest import event as rollout_event
from tests.support.managers import a_conversation_manager, a_loaded_thread
from tests.support.nerve import held

NOW = datetime(2026, 7, 16, 10, 0, 0, tzinfo=UTC)


def final_parts(events: Iterable[StreamEvents[str]]) -> list[tuple[str, JsonValue]]:
    """Compare completed content; app-server command wrappers rename rollout args."""
    parts: list[tuple[str, JsonValue]] = []
    for event in events:
        if isinstance(event, PartEndEvent) and isinstance(
            event.part, TextPart | ThinkingPart
        ):
            parts.append((event.part.part_kind, event.part.content))
        elif isinstance(event, FunctionToolCallEvent):
            args = event.part.args_as_dict()
            parts.append(
                (
                    "call",
                    {
                        "id": event.part.tool_call_id,
                        "command": args.get("command", args.get("cmd")),
                        "cwd": args.get("cwd", args.get("workdir")),
                    },
                )
            )
        elif isinstance(event, FunctionToolResultEvent):
            assert isinstance(event.part.content, str)
            parts.append(
                (
                    "result",
                    {"id": event.part.tool_call_id, "content": event.part.content},
                )
            )
    return parts


@pytest.mark.parametrize("window", [None, 0, 262144])
def test_rollout_usage_preserves_reported_context_capacity(window: int | None) -> None:
    usage = CodexTranscriptTailer.parse_usage(
        {
            "info": {
                "last_token_usage": {"input_tokens": 12},
                "model_context_window": window,
            }
        }
    )
    assert usage is not None
    assert usage.input_tokens == 12
    assert usage.details.get("model_context_window") == (window or None)


def test_rollout_parts_match_the_completed_driven_parts() -> None:
    driven = CodexRunAccumulator()
    events: list[StreamEvents[str]] = []
    for delta in ("check", "ing"):
        events.extend(
            driven.consume(
                notification(
                    "item/reasoning/delta",
                    ReasoningTextDeltaNotification(
                        content_index=0,
                        delta=delta,
                        item_id="reasoning-1",
                        thread_id=SESSION_ID,
                        turn_id=TURN_ID,
                    ),
                )
            )
        )
    events.extend(
        driven.consume(
            notification(
                "item/completed",
                ItemCompletedNotification(
                    completed_at_ms=1,
                    thread_id=SESSION_ID,
                    turn_id=TURN_ID,
                    item=ThreadItem.model_validate(
                        {
                            "type": "reasoning",
                            "id": "reasoning-1",
                            "content": ["checking"],
                            "summary": [],
                        }
                    ),
                ),
            )
        )
    )
    events.extend(
        driven.consume(
            notification(
                "item/started",
                ItemStartedNotification(
                    started_at_ms=1,
                    thread_id=SESSION_ID,
                    turn_id=TURN_ID,
                    item=command_item(status=CommandExecutionStatus.in_progress),
                ),
            )
        )
    )
    events.extend(
        driven.consume(
            notification(
                "item/completed",
                ItemCompletedNotification(
                    completed_at_ms=2,
                    thread_id=SESSION_ID,
                    turn_id=TURN_ID,
                    item=command_item(
                        status=CommandExecutionStatus.completed,
                        aggregated_output="ok",
                        exit_code=0,
                    ),
                ),
            )
        )
    )
    for delta in ("All ", "done"):
        events.extend(
            driven.consume(
                notification(
                    "item/agentMessage/delta",
                    AgentMessageDeltaNotification(
                        delta=delta,
                        item_id="msg-1",
                        thread_id=SESSION_ID,
                        turn_id=TURN_ID,
                    ),
                )
            )
        )
    events.extend(
        driven.consume(
            notification(
                "item/completed",
                ItemCompletedNotification(
                    completed_at_ms=3,
                    thread_id=SESSION_ID,
                    turn_id=TURN_ID,
                    item=ThreadItem.model_validate(
                        {
                            "type": "agentMessage",
                            "id": "msg-1",
                            "text": "All done",
                            "phase": "final_answer",
                        }
                    ),
                ),
            )
        )
    )

    turn = OpenTurn(TURN_ID, 0, 0, NOW, "local")
    payloads: list[JsonObject] = [
        {
            "type": "reasoning",
            "summary": [{"type": "summary_text", "text": "checking"}],
        },
        {
            "type": "function_call",
            "call_id": "cmd-1",
            "name": "exec_command",
            "arguments": '{"cmd":"pytest","workdir":"/repo"}',
        },
        {"type": "function_call_output", "call_id": "cmd-1", "output": "ok"},
        {
            "type": "message",
            "role": "assistant",
            "phase": "final_answer",
            "content": [{"type": "output_text", "text": "All done"}],
        },
    ]
    tailed = [
        event
        for payload in payloads
        for event in CodexTranscriptTailer.consume_response_item(
            turn,
            RolloutLine(timestamp=NOW, type="response_item", payload=payload),
        )
    ]
    assert [type(event) for event in tailed] == [
        PartStartEvent,
        PartEndEvent,
        FunctionToolCallEvent,
        FunctionToolResultEvent,
        PartStartEvent,
        PartEndEvent,
    ]
    assert final_parts(tailed) == final_parts(events)
    assert [part.part_kind for message in turn.messages for part in message.parts] == [
        "thinking",
        "builtin-tool-call",
        "builtin-tool-return",
        "text",
    ]


def test_confirmed_rollout_plan_matches_live_checklist() -> None:
    owner = uuid7()
    live = CodexRunAccumulator(conversation_id=owner)
    live.begin("work")
    update = notification(
        "turn/plan/updated",
        TurnPlanUpdatedNotification.model_validate(
            {
                "threadId": SESSION_ID,
                "turnId": TURN_ID,
                "plan": [{"step": "Check", "status": "inProgress"}],
            }
        ),
    )
    [snapshot] = live.consume(update)
    assert isinstance(snapshot, TodoSnapshotEvent)
    assert snapshot.conversation_id == owner
    assert snapshot.items[0].status == "in_progress"
    assert not list(live.consume(update))
    list(
        live.consume(
            notification(
                "turn/completed",
                TurnCompletedNotification.model_validate(
                    {
                        "threadId": SESSION_ID,
                        "turn": {
                            "id": TURN_ID,
                            "items": [],
                            "itemsView": "full",
                            "status": "completed",
                        },
                    }
                ),
            )
        )
    )
    saved = live.messages[-1].metadata
    assert saved is not None
    assert saved["todo_snapshot"] == snapshot.model_dump(mode="json")

    turn = OpenTurn(TURN_ID, 0, 0, NOW, "local", checklist=NativeChecklist(owner))
    args = '{"plan":[{"step":"Check","status":"in_progress"}]}'
    for call_id, arguments, output, expected in [
        ("failed", args, "invalid arguments", []),
        ("invalid", "{}", "Plan updated", []),
        ("success", args, "Plan updated", [snapshot]),
        ("duplicate", args, "Plan updated", []),
        (
            "clear",
            '{"plan":[]}',
            "Plan updated",
            [TodoSnapshotEvent(conversation_id=owner, items=())],
        ),
    ]:
        call = RolloutLine(
            timestamp=NOW,
            type="response_item",
            payload={
                "type": "function_call",
                "name": "update_plan",
                "call_id": call_id,
                "arguments": arguments,
            },
        )
        result = RolloutLine(
            timestamp=NOW,
            type="response_item",
            payload={
                "type": "function_call_output",
                "call_id": call_id,
                "output": output,
            },
        )
        events = [
            event
            for line in (call, result)
            for event in CodexTranscriptTailer.consume_response_item(turn, line)
        ]
        assert [e for e in events if isinstance(e, TodoSnapshotEvent)] == expected
        if expected:
            saved = turn.messages[-1].metadata
            assert saved is not None
            assert saved["todo_snapshot"] == expected[0].model_dump(mode="json")


def test_rollout_keeps_commentary_and_reasoning_formats_separate() -> None:
    turn = OpenTurn(TURN_ID, 0, 0, NOW, "local")
    payloads: list[JsonObject] = [
        {
            "type": "message",
            "role": "assistant",
            "phase": "commentary",
            "content": [{"type": "output_text", "text": "I am checking the setup."}],
        },
        {
            "type": "reasoning",
            "content": [{"type": "reasoning_text", "text": "Detailed reasoning"}],
            "summary": [
                {"type": "summary_text", "text": "**Awaiting macOS admin setup**"}
            ],
        },
    ]
    events = [
        event
        for payload in payloads
        for event in CodexTranscriptTailer.consume_response_item(
            turn,
            RolloutLine(timestamp=NOW, type="response_item", payload=payload),
        )
    ]
    parts = [event.part for event in events if isinstance(event, PartEndEvent)]
    assert isinstance(parts[0], TextPart)
    assert parts[0].content == "I am checking the setup."
    assert turn.answer == ""
    assert isinstance(parts[1], ThinkingPart)
    assert parts[1].provider_details == {"reasoning_format": "reasoning"}
    assert isinstance(parts[2], ThinkingPart)
    assert parts[2].provider_details == {"reasoning_format": "summary"}
    assert parts[2].content == "**Awaiting macOS admin setup**"
    assert [part.part_kind for message in turn.messages for part in message.parts] == [
        "text",
        "thinking",
        "thinking",
    ]


@pytest.mark.parametrize("readable", [None, "content", "summary"])
def test_encrypted_reasoning_keeps_one_part_without_copying_ciphertext(
    readable: str | None,
) -> None:
    turn = OpenTurn(TURN_ID, 0, 0, NOW, "local")
    payload: JsonObject = {
        "type": "reasoning",
        "id": "reasoning-1",
        "content": None,
        "summary": [],
        "encrypted_content": "opaque-ciphertext",
    }
    if readable is not None:
        payload[readable] = [{"text": "Readable reasoning"}]
    events = list(
        CodexTranscriptTailer.consume_response_item(
            turn, RolloutLine(timestamp=NOW, type="response_item", payload=payload)
        )
    )
    assert [type(event) for event in events] == [PartStartEvent, PartEndEvent]
    completed = events[-1]
    assert isinstance(completed, PartEndEvent)
    part = completed.part
    assert isinstance(part, ThinkingPart)
    assert part.content == ("Readable reasoning" if readable else "")
    if readable is None:
        assert part.id == "reasoning-1"
        assert part.provider_name == "openai_codex"
    else:
        assert part.provider_details == {
            "reasoning_format": "summary" if readable == "summary" else "reasoning"
        }
    assert len(turn.messages) == 1
    assert turn.messages[0].parts == [part]
    assert "opaque-ciphertext" not in str(turn.messages)


@pytest.mark.parametrize("encrypted", [None, "", False])
def test_empty_reasoning_without_ciphertext_does_not_create_a_placeholder(
    encrypted: JsonValue,
) -> None:
    turn = OpenTurn(TURN_ID, 0, 0, NOW, "local")
    events = list(
        CodexTranscriptTailer.consume_response_item(
            turn,
            RolloutLine(
                timestamp=NOW,
                type="response_item",
                payload={
                    "type": "reasoning",
                    "content": None,
                    "summary": [],
                    "encrypted_content": encrypted,
                },
            ),
        )
    )
    assert events == []
    assert turn.messages == []


@pytest.mark.parametrize("status", ["completed", "failed", "declined"])
def test_native_command_items_keep_classifications_without_duplicate_calls(
    status: str,
) -> None:
    turn = OpenTurn(TURN_ID, 0, 0, NOW, "local")
    line = RolloutLine(
        timestamp=NOW,
        type="event_msg",
        payload={
            "type": "item_completed",
            "item": {
                "type": "CommandExecution",
                "id": "nested-command",
                "command": ["cat", "app.py"],
                "cwd": "/repo",
                "status": status,
                "aggregated_output": "contents",
                "parsed_cmd": [
                    {
                        "type": "read",
                        "cmd": "cat app.py",
                        "name": "app.py",
                        "path": "/repo/app.py",
                    }
                ],
            },
        },
    )
    events = list(CodexTranscriptTailer.consume_completed_command(turn, line))
    call, result = events
    assert isinstance(call, FunctionToolCallEvent)
    assert isinstance(result, FunctionToolResultEvent)
    assert isinstance(result.part, ToolReturnPart)
    assert call.part.args_as_dict()["commandActions"] == [
        {"type": "read", "cmd": "cat app.py", "name": "app.py", "path": "/repo/app.py"}
    ]
    assert (
        result.part.outcome
        == {"completed": "success", "failed": "failed", "declined": "denied"}[status]
    )
    saved = turn.messages[0].parts[0]
    assert isinstance(saved, NativeToolCallPart)
    assert saved.args == call.part.args
    assert list(CodexTranscriptTailer.consume_completed_command(turn, line)) == []

    turn.messages.clear()
    turn.pending_calls[saved.tool_call_id] = saved
    assert list(CodexTranscriptTailer.consume_completed_command(turn, line)) == []
    assert turn.messages == []


@pytest.fixture
async def db(in_memory_engine: AsyncEngine) -> None:
    return


@pytest.mark.usefixtures("db")
@pytest.mark.parametrize("kind", ["function_call", "custom_tool_call"])
async def test_tool_start_reaches_subscribers_before_a_result_or_turn_end(
    kind: str,
) -> None:
    octomate = Octomate()
    tailer = CodexTranscriptTailer(
        agent_tentacle_id="codex",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )
    async with octomate.nerves.events.subscribe(
        ThreadTopic(ThreadKey.model_validate(SESSION_ADDRESS))
    ) as live:
        async with octomate.nerves.events.publish(SESSION_ADDRESS) as publisher:
            state, _ = await tailer.attach_remote(
                SESSION_ID, ROLLOUT_LABEL, SENDER, SESSION_ADDRESS, publisher
            )
            await feed_records(
                tailer,
                state,
                [
                    {
                        "timestamp": NOW.isoformat(),
                        "type": "event_msg",
                        "payload": {"type": "task_started", "turn_id": TURN_ID},
                    },
                    {
                        "timestamp": NOW.isoformat(),
                        "type": "response_item",
                        "payload": {
                            "type": kind,
                            "call_id": "cmd-1",
                            "name": "exec_command",
                            "arguments": '{"cmd":"sleep 10"}',
                        },
                    },
                ],
            )
            with anyio.fail_after(1):
                assert (await live.receive()).event.event_kind == "run_started"
                call = (await live.receive()).event
            assert isinstance(call, FunctionToolCallEvent)
            assert call.part.tool_call_id == "cmd-1"
            tailer.detach_remote(state)


@pytest.mark.usefixtures("db")
async def test_completed_command_activity_is_published_and_saved() -> None:
    octomate = Octomate()
    tailer = CodexTranscriptTailer(
        agent_tentacle_id="codex",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )
    async with octomate.nerves.events.subscribe(
        ThreadTopic(ThreadKey.model_validate(SESSION_ADDRESS))
    ) as live:
        async with octomate.nerves.events.publish(SESSION_ADDRESS) as publisher:
            state, _ = await tailer.attach_remote(
                SESSION_ID, ROLLOUT_LABEL, SENDER, SESSION_ADDRESS, publisher
            )
            await feed_records(
                tailer,
                state,
                [
                    {
                        "timestamp": NOW.isoformat(),
                        "type": "event_msg",
                        "payload": {"type": "task_started", "turn_id": TURN_ID},
                    },
                    {
                        "timestamp": NOW.isoformat(),
                        "type": "event_msg",
                        "payload": {
                            "type": "item_completed",
                            "item": {
                                "type": "CommandExecution",
                                "id": "command-read",
                                "command": ["cat", "app.py"],
                                "cwd": "/repo",
                                "status": "completed",
                                "aggregated_output": "contents",
                                "parsed_cmd": [{"type": "read"}],
                            },
                        },
                    },
                    {
                        "timestamp": NOW.isoformat(),
                        "type": "event_msg",
                        "payload": {"type": "task_complete", "turn_id": TURN_ID},
                    },
                ],
            )
            with anyio.fail_after(1):
                assert isinstance((await live.receive()).event, RunStartedEvent)
                call = (await live.receive()).event
                result = (await live.receive()).event
            assert isinstance(call, FunctionToolCallEvent)
            assert isinstance(result, FunctionToolResultEvent)
            assert call.part.args_as_dict()["commandActions"] == [{"type": "read"}]
            assert state.conversation is not None
            stored = await octomate.conversations.get(state.conversation.id)
            saved = (await a_conversation_manager().history(stored.id))[0].parts[0]
            assert isinstance(saved, NativeToolCallPart)
            assert saved.args == call.part.args
            tailer.detach_remote(state)


@pytest.mark.usefixtures("db")
async def test_encrypted_reasoning_placeholder_is_published_and_saved() -> None:
    octomate = Octomate()
    tailer = CodexTranscriptTailer(
        agent_tentacle_id="codex",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )
    async with octomate.nerves.events.subscribe(
        ThreadTopic(ThreadKey.model_validate(SESSION_ADDRESS))
    ) as live:
        async with octomate.nerves.events.publish(SESSION_ADDRESS) as publisher:
            state, _ = await tailer.attach_remote(
                SESSION_ID, ROLLOUT_LABEL, SENDER, SESSION_ADDRESS, publisher
            )
            await feed_records(
                tailer,
                state,
                [
                    {
                        "timestamp": NOW.isoformat(),
                        "type": "event_msg",
                        "payload": {"type": "task_started", "turn_id": TURN_ID},
                    },
                    {
                        "timestamp": NOW.isoformat(),
                        "type": "response_item",
                        "payload": {
                            "type": "reasoning",
                            "id": "reasoning-1",
                            "content": None,
                            "summary": [],
                            "encrypted_content": "opaque-ciphertext",
                        },
                    },
                    {
                        "timestamp": NOW.isoformat(),
                        "type": "event_msg",
                        "payload": {"type": "task_complete", "turn_id": TURN_ID},
                    },
                ],
            )
            assert state.conversation is not None
            stored = await octomate.conversations.get(state.conversation.id)
            assert len(await a_conversation_manager().history(stored.id)) == 1
            part = (await a_conversation_manager().history(stored.id))[0].parts[0]
            assert isinstance(part, ThinkingPart)
            assert part.content == ""
            assert part.id == "reasoning-1"
            assert part.provider_name == "openai_codex"
            assert "opaque-ciphertext" not in str(
                await a_conversation_manager().history(stored.id)
            )
            tailer.detach_remote(state)
        events = [impulse.event for impulse in held(live)]
        assert [event.event_kind for event in events] == [
            "run_started",
            "part_start",
            "part_end",
            "run_result",
            "run_ended",
        ]
        completed = events[2]
        assert isinstance(completed, PartEndEvent)
        assert completed.part == part


@pytest.mark.usefixtures("db")
async def test_live_turn_restarts_then_settles_and_committed_replay_is_silent(
    tmp_path: Path,
) -> None:
    path = tmp_path / "rollout.jsonl"
    write_rollout(path)
    records = path.read_text().splitlines()
    octomate = Octomate()
    tailer = CodexTranscriptTailer(
        agent_tentacle_id="codex",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )
    key = ThreadKey.model_validate(SESSION_ADDRESS)
    async with octomate.nerves.events.subscribe(ThreadTopic(key)) as live:
        for finished in (False, True, True):
            async with octomate.nerves.events.publish(SESSION_ADDRESS) as publisher:
                state, _ = await tailer.attach_remote(
                    SESSION_ID, ROLLOUT_LABEL, SENDER, SESSION_ADDRESS, publisher
                )
                offset = 0
                for raw in records if finished else records[:-1]:
                    end = offset + len(raw.encode()) + 1
                    async with aclosing(
                        tailer.feed_remote(state, None, raw, offset, end)
                    ) as events:
                        async for decoded in events:
                            wire = to_wire(decoded)
                            if wire is not None:
                                await state.impulses.send(
                                    Impulse(wire, state.address, replay=state.replay)
                                )
                    offset = end
                tailer.detach_remote(state)
            events = held(live)
            if finished and not events:
                break
            started = events[0].event
            assert isinstance(started, RunStartedEvent)
            assert started.sender == SENDER
            prompt = events[1].event
            assert isinstance(prompt, EnqueuedMessagesEvent)
            thread = await a_loaded_thread(octomate.threads, key)
            assert [
                str(row.id) for row in thread.messages if row.direction == "inbound"
            ] == [prompt.enqueue_id]
            if finished:
                ended = events[-1].event
                assert isinstance(ended, RunEndedEvent)
                assert ended.thread_message_id == next(
                    row.id for row in thread.messages if row.direction == "outbound"
                )
            else:
                assert all(event.event.event_kind != "run_ended" for event in events)
        else:
            pytest.fail("a committed replay published events")
    assert not octomate.active_reflexes


@pytest.mark.usefixtures("db")
@pytest.mark.parametrize("fail_at", ["run", "ledger", "compaction"])
async def test_failed_commit_never_publishes_run_ended(
    monkeypatch: pytest.MonkeyPatch, fail_at: str
) -> None:
    octomate = Octomate()
    tailer = CodexTranscriptTailer(
        agent_tentacle_id="codex",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )
    owner = octomate.threads if fail_at == "ledger" else octomate.conversations
    method = {
        "run": "record_external_run",
        "ledger": "bind_native_run",
        "compaction": "record_external_compaction",
    }[fail_at]
    monkeypatch.setattr(
        owner, method, AsyncMock(side_effect=RuntimeError("commit failed"))
    )
    async with octomate.nerves.events.subscribe(
        ThreadTopic(ThreadKey.model_validate(SESSION_ADDRESS))
    ) as live:
        async with octomate.nerves.events.publish(SESSION_ADDRESS) as publisher:
            state, _ = await tailer.attach_remote(
                SESSION_ID, ROLLOUT_LABEL, SENDER, SESSION_ADDRESS, publisher
            )
            with pytest.raises(RuntimeError, match="commit failed"):
                await feed_records(
                    tailer,
                    state,
                    [
                        {
                            "timestamp": NOW.isoformat(),
                            "type": "event_msg",
                            "payload": {"type": "task_started", "turn_id": TURN_ID},
                        },
                        {
                            "timestamp": NOW.isoformat(),
                            "type": "compacted"
                            if fail_at == "compaction"
                            else "event_msg",
                            "payload": {"message": "summary"}
                            if fail_at == "compaction"
                            else {"type": "user_message", "message": "hello"},
                        },
                        {
                            "timestamp": NOW.isoformat(),
                            "type": "event_msg",
                            "payload": {"type": "task_complete", "turn_id": TURN_ID},
                        },
                    ],
                )
            tailer.detach_remote(state)
        assert all(impulse.event.event_kind != "run_ended" for impulse in held(live))


@pytest.mark.usefixtures("db")
@pytest.mark.parametrize("prompt_hook", [False, True])
@pytest.mark.parametrize("stop_before_completion", [False, True])
async def test_compaction_only_tasks_never_write_a_run(
    monkeypatch: pytest.MonkeyPatch, prompt_hook: bool, stop_before_completion: bool
) -> None:
    octomate = Octomate()
    record_run = AsyncMock(
        side_effect=AssertionError("Compaction must not write a run")
    )
    monkeypatch.setattr(octomate.conversations, "record_external_run", record_run)
    ingest, tailer = wired(octomate)
    key = ThreadKey.model_validate(SESSION_ADDRESS)
    records = [
        {
            "timestamp": NOW.isoformat(),
            "type": "event_msg",
            "payload": {"type": "task_started", "turn_id": TURN_ID},
        },
        {
            "timestamp": NOW.isoformat(),
            "type": "compacted",
            "payload": {"message": "summary"},
        },
        {
            "timestamp": NOW.isoformat(),
            "type": "event_msg",
            "payload": {"type": "task_complete", "turn_id": TURN_ID},
        },
    ]
    async with octomate.nerves.events.subscribe(ThreadTopic(key)) as live:
        async with octomate.nerves.events.publish(SESSION_ADDRESS) as publisher:
            state, _ = await tailer.attach_remote(
                SESSION_ID, ROLLOUT_LABEL, SENDER, SESSION_ADDRESS, publisher
            )
            if prompt_hook:
                await ingest.handle(
                    CodexHookInput(
                        hook_event_name="UserPromptSubmit",
                        session_id=SESSION_ID,
                        turn_id=TURN_ID,
                    )
                )
            assert state.conversation is not None
            assert not (await octomate.conversations.get(state.conversation.id)).runs
            offset = await feed_records(tailer, state, records[:2])
            assert not (await octomate.conversations.get(state.conversation.id)).runs
            stop = CodexHookInput(
                hook_event_name="Stop", session_id=SESSION_ID, turn_id=TURN_ID
            )
            if stop_before_completion:
                await ingest.handle(stop)
            await feed_records(tailer, state, records[2:], start=offset)
            if stop_before_completion:
                assert state.stop_event.is_set()
            tailer.detach_remote(state)
            if not stop_before_completion:
                await ingest.handle(stop)
            assert state.conversation is not None
            stored = await octomate.conversations.get(state.conversation.id)
            assert not stored.runs
            assert not (await a_conversation_manager().history(stored.id))
            state, _ = await tailer.attach_remote(
                SESSION_ID, ROLLOUT_LABEL, SENDER, SESSION_ADDRESS, publisher
            )
            await feed_records(tailer, state, records)
            tailer.detach_remote(state)
        async with async_session() as session:
            assert await session.count(ExternalAgentRun) == 0
            assert await session.count(ExternalCompaction) == 1
        thread = await a_loaded_thread(octomate.threads, key)
        assert not thread.messages
        record_run.assert_not_awaited()
        assert [impulse.event.event_kind for impulse in held(live)] == [
            "run_started",
            "run_ended",
            "run_started",
            "run_ended",
        ]


@pytest.mark.usefixtures("db")
@pytest.mark.parametrize("item_type", ["custom_tool_call", "reasoning", "unsupported"])
async def test_compaction_does_not_discard_interrupted_model_activity(
    item_type: str,
) -> None:
    octomate = Octomate()
    _, tailer = wired(octomate)
    async with octomate.nerves.events.publish(SESSION_ADDRESS) as publisher:
        state, _ = await tailer.attach_remote(
            SESSION_ID, ROLLOUT_LABEL, SENDER, SESSION_ADDRESS, publisher
        )
        await feed_records(
            tailer,
            state,
            [
                rollout_event(0, "task_started", turn_id=TURN_ID),
                {
                    "timestamp": NOW.isoformat(),
                    "type": "response_item",
                    "payload": {
                        "type": item_type,
                        "call_id": "pending-call",
                        "name": "exec",
                        "input": "pwd",
                    },
                },
                {
                    "timestamp": NOW.isoformat(),
                    "type": "compacted",
                    "payload": {"message": "summary"},
                },
                rollout_event(3, "turn_aborted", turn_id=TURN_ID),
            ],
        )
        tailer.detach_remote(state)
    assert state.conversation is not None
    stored = await octomate.conversations.get(state.conversation.id)
    assert [run.id for run in stored.runs] == [f"{SESSION_ID}:{TURN_ID}"]
    assert not (await a_conversation_manager().history(stored.id))


@pytest.mark.usefixtures("db")
@pytest.mark.parametrize("terminal", ["task_complete", "turn_aborted"])
async def test_empty_reserved_turn_commits_its_checkpoint_and_settles(
    terminal: str,
) -> None:
    octomate = Octomate()
    tailer = CodexTranscriptTailer(
        agent_tentacle_id="codex",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )
    async with octomate.nerves.events.subscribe(
        ThreadTopic(ThreadKey.model_validate(SESSION_ADDRESS))
    ) as live:
        async with octomate.nerves.events.publish(SESSION_ADDRESS) as publisher:
            state, _ = await tailer.attach_remote(
                SESSION_ID, ROLLOUT_LABEL, SENDER, SESSION_ADDRESS, publisher
            )
            assert state.conversation is not None
            await octomate.conversations.record_external_run(
                state.conversation,
                run_id=f"{SESSION_ID}:{TURN_ID}",
                native_turn_id=TURN_ID,
                native_session_id=SESSION_ID,
            )
            await feed_records(
                tailer,
                state,
                [
                    {
                        "timestamp": NOW.isoformat(),
                        "type": "event_msg",
                        "payload": {"type": "task_started", "turn_id": TURN_ID},
                    },
                    {
                        "timestamp": NOW.isoformat(),
                        "type": "event_msg",
                        "payload": {"type": terminal, "turn_id": TURN_ID},
                    },
                ],
            )
            stored = await octomate.conversations.get(state.conversation.id)
            assert stored.native_run_ids == {f"{SESSION_ID}:{TURN_ID}"}
            assert not (await a_conversation_manager().history(stored.id))
            tailer.detach_remote(state)
        assert [impulse.event.event_kind for impulse in held(live)] == [
            "run_started",
            "run_result",
            "run_ended",
        ]


@pytest.mark.usefixtures("db")
@pytest.mark.parametrize("finished", [False, True])
@pytest.mark.parametrize("unmodeled_tail", [False, True])
async def test_catchup_offset_preserves_history_without_replaying_activity(
    tmp_path: Path, finished: bool, unmodeled_tail: bool
) -> None:
    path = tmp_path / "rollout.jsonl"
    write_rollout(path)
    records = path.read_text().splitlines()
    prefix = records if finished else records[:-1]
    if unmodeled_tail:
        prefix = [*prefix, "{}"]
    app = Octomate()
    _, tailer = wired(app)
    async with app.nerves.events.subscribe(
        ThreadTopic(ThreadKey.model_validate(SESSION_ADDRESS))
    ) as live:
        async with app.nerves.events.publish(SESSION_ADDRESS) as publisher:
            state, _ = await tailer.attach_remote(
                SESSION_ID, ROLLOUT_LABEL, SENDER, SESSION_ADDRESS, publisher
            )
            state.catchup_end = sum(len(raw.encode()) + 1 for raw in prefix)
            offset = 0
            for raw in prefix:
                end = offset + len(raw.encode()) + 1
                async with aclosing(
                    tailer.feed_remote(state, None, raw, offset, end)
                ) as events:
                    async for decoded in events:
                        wire = to_wire(decoded)
                        if wire is not None:
                            await state.impulses.send(
                                Impulse(wire, state.address, replay=state.replay)
                            )
                offset = end
        events = held(live)
        assert events
        assert all(impulse.replay for impulse in events[:-1])
        assert events[-1].replay == finished
        assert events[-1].event.event_kind == (
            "run_ended" if finished else "run_activity_changed"
        )
        assert state.catchup_end == 0
        if not finished:
            async with app.nerves.events.publish(SESSION_ADDRESS) as publisher:
                state.impulses = publisher
                assert state.open_turn is not None
                assert state.open_turn.native is not None
                raw = records[-1]
                async with aclosing(
                    tailer.feed_remote(
                        state, None, raw, offset, offset + len(raw.encode()) + 1
                    )
                ) as events:
                    async for decoded in events:
                        wire = to_wire(decoded)
                        if wire is not None:
                            await state.impulses.send(
                                Impulse(wire, state.address, replay=state.replay)
                            )
            assert all(not impulse.replay for impulse in held(live))
        assert state.conversation is not None
        stored = await app.conversations.get(state.conversation.id)
        assert stored.native_run_ids == {f"{SESSION_ID}:{TURN_ID}"}
        assert await app.conversations.history(stored.id)
        tailer.detach_remote(state)


@pytest.mark.usefixtures("db")
async def test_legacy_unscoped_codex_run_is_not_duplicated_on_replay() -> None:
    app = Octomate()
    _, tailer = wired(app)
    conversation = await tailer.ensure_session(SESSION_ID)
    await app.conversations.record_external_run(
        conversation,
        run_id=TURN_ID,
        native_session_id=SESSION_ID,
        end_offset=128,
    )
    async with app.nerves.events.publish(SESSION_ADDRESS) as publisher:
        state, _ = await tailer.attach_remote(
            SESSION_ID, ROLLOUT_LABEL, SENDER, SESSION_ADDRESS, publisher
        )
        await feed_records(
            tailer,
            state,
            [
                rollout_event(0, "task_started", turn_id=TURN_ID),
                rollout_event(1, "user_message", message="hello"),
                rollout_event(2, "task_complete", turn_id=TURN_ID),
            ],
        )
        tailer.detach_remote(state)
    stored = await app.conversations.get(conversation.id)
    assert [run.id for run in stored.runs] == [TURN_ID]
