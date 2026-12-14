from __future__ import annotations

import json
from typing import Literal

import pytest
from acp import schema
from pydantic import BaseModel, ConfigDict
from pydantic_ai.messages import (
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    NativeToolCallPart,
    NativeToolReturnPart,
    OutputToolCallEvent,
    OutputToolResultEvent,
    PartDeltaEvent,
    PartEndEvent,
    PartStartEvent,
    SystemPromptPart,
    TextPart,
    TextPartDelta,
    ThinkingPart,
    ThinkingPartDelta,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage
from uuid_utils.compat import uuid7

from octomate.events import (
    ActionBatchEvent,
    ReflexAsleepEvent,
    ReflexAwakeEvent,
    ResultSegmentEvent,
    ResultTextDeltaEvent,
    RunActivityChangedEvent,
    RunEndedEvent,
    RunResultEvent,
    RunStartedEvent,
    TodoSnapshotEvent,
    WireEvent,
    to_wire,
)
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.messages import ModelRequest, ModelResponse
from octomate.schemas.segments import (
    MarkdownSegment,
    MessageSegment,
    ReplySegment,
    TextSegment,
)
from octomate.schemas.thread import ThreadMessage
from octomate.schemas.todos import TodoEntry
from octomate.tentacles.acp.adapter import AcpTranslator
from octomate.tentacles.inkling.agent import Agent


def test_history_replays_native_tools_and_omits_internal_prompts() -> None:
    translator = AcpTranslator()
    assert (
        translator.replay(
            ModelRequest(
                parts=[
                    SystemPromptPart("Private instructions"),
                    UserPromptPart("Dressed prompt"),
                    ToolReturnPart(
                        "final_result", "Final result processed.", tool_call_id="output"
                    ),
                ]
            )
        )
        == []
    )
    updates = translator.replay(
        ModelResponse(
            parts=[
                ThinkingPart("Thinking"),
                NativeToolCallPart(
                    "read",
                    {"path": "/file"},
                    tool_call_id="native",
                    provider_name="acp",
                ),
                NativeToolReturnPart(
                    "read",
                    "File missing",
                    tool_call_id="native",
                    provider_name="acp",
                    outcome="failed",
                ),
                TextPart("Answer"),
            ]
        )
    )
    assert [update.session_update for update in updates] == [
        "agent_thought_chunk",
        "tool_call",
        "tool_call_update",
        "agent_message_chunk",
    ]
    assert isinstance(updates[1], schema.ToolCallStart)
    assert updates[1].raw_input == {"path": "/file"}
    assert isinstance(updates[2], schema.ToolCallProgress)
    assert updates[2].status == "failed"
    assert updates[2].raw_output == "File missing"


def test_single_plan_replaces_and_clears_only_the_changed_checklist() -> None:
    translator = AcpTranslator()
    first = TodoSnapshotEvent(
        conversation_id=uuid7(),
        checklist_id="work",
        items=(TodoEntry(content="A", status="blocked"),),
    )
    second = TodoSnapshotEvent(
        conversation_id=uuid7(),
        checklist_id="work",
        items=(TodoEntry(content="B", status="in_progress"),),
    )
    done = first.model_copy(
        update={"items": (TodoEntry(content="A", status="completed"),)}
    )
    snapshots = [
        first,
        second,
        done,
        done.model_copy(update={"items": ()}),
        second.model_copy(update={"items": ()}),
    ]
    plans = []
    for snapshot in snapshots:
        translator.start_prompt()
        [update] = translator.translate(snapshot)
        assert isinstance(update, schema.AgentPlanUpdate)
        plans.append([(entry.content, entry.status) for entry in update.entries])
    assert plans == [
        [("A", "pending")],
        [("A", "pending"), ("B", "in_progress")],
        [("A", "completed"), ("B", "in_progress")],
        [("B", "in_progress")],
        [],
    ]


def test_replay_native_and_acp_checklists_with_session_unique_plan_ids() -> None:
    translator = AcpTranslator(supports_plans=True)
    conversation_id = uuid7()
    snapshots = [
        TodoSnapshotEvent(
            conversation_id=conversation_id,
            checklist_id=key,
            items=(TodoEntry(content="Check", status="pending"),),
        )
        for key in (None, "a", "b")
    ]
    native = ModelResponse(
        parts=[], metadata={"todo_snapshot": snapshots[0].model_dump(mode="json")}
    )
    acp = ModelResponse(
        parts=[],
        metadata={
            "todo_snapshots": [
                snapshot.model_dump(mode="json") for snapshot in snapshots[1:]
            ]
        },
    )
    replayed = translator.replay(native) + translator.replay(acp)
    assert replayed == [
        update for snapshot in snapshots for update in translator.translate(snapshot)
    ]
    assert [
        update.plan.id
        for update in replayed
        if isinstance(update, schema.AgentPlanContentUpdate)
    ] == [
        str(conversation_id),
        f"{conversation_id}:a",
        f"{conversation_id}:b",
    ]
    [removed] = translator.translate(snapshots[1].model_copy(update={"items": ()}))
    assert isinstance(removed, schema.AgentPlanRemovedUpdate)
    assert removed.id == f"{conversation_id}:a"


def test_history_omits_notices_and_resets_tool_ids_for_each_prompt() -> None:
    translator = AcpTranslator()
    response = ModelResponse(parts=[ToolCallPart("echo", {}, tool_call_id="same-id")])
    assert isinstance(translator.replay(response)[0], schema.ToolCallStart)
    message = ThreadMessage(
        thread_id=uuid7(),
        sender_id=uuid7(),
        actor_kind="human",
        direction="inbound",
        message_text="Original prompt",
    )
    [update] = translator.replay(message)
    assert isinstance(update, schema.UserMessageChunk)
    assert isinstance(update.content, schema.TextContentBlock)
    assert update.content.text == "Original prompt"
    assert isinstance(translator.replay(response)[0], schema.ToolCallStart)
    message.actor_kind = "system"
    assert translator.replay(message) == []


@pytest.mark.parametrize("segments", [False, True])
async def test_harness_stream_reaches_acp_once(segments: bool) -> None:
    agent = (
        Agent(
            TestModel(custom_output_args=[{"type": "text", "data": {"text": "Hello"}}]),
            output_type=list[MessageSegment],
        )
        if segments
        else Agent(TestModel(custom_output_text="Hello"))
    )
    translator = AcpTranslator()
    received: list[str] = []

    async for event in agent.stream_events("Say hello"):
        wire = to_wire(event)
        if wire is None:
            continue
        for update in translator.translate(wire):
            assert isinstance(update, schema.AgentMessageChunk)
            assert isinstance(update.content, schema.TextContentBlock)
            received.append(update.content.text)

    assert "".join(received) == "Hello"


def test_text_and_thinking_stream_without_replaying_part_ends_or_final_output() -> None:
    translator = AcpTranslator()
    events: list[WireEvent] = [
        PartStartEvent(index=0, part=ThinkingPart(content="Consider")),
        PartDeltaEvent(index=0, delta=ThinkingPartDelta(content_delta=" this")),
        PartEndEvent(index=0, part=ThinkingPart(content="Consider this")),
        PartStartEvent(index=1, part=TextPart(content="Hello")),
        PartDeltaEvent(index=1, delta=TextPartDelta(content_delta=" world")),
        PartEndEvent(index=1, part=TextPart(content="Hello world")),
        RunResultEvent(output="Hello world", usage=RunUsage()),
    ]
    updates = [update for event in events for update in translator.translate(event)]

    assert [
        update.model_dump(mode="json", by_alias=True, exclude_none=True)
        for update in updates
    ] == [
        {
            "sessionUpdate": "agent_thought_chunk",
            "content": {"type": "text", "text": "Consider"},
        },
        {
            "sessionUpdate": "agent_thought_chunk",
            "content": {"type": "text", "text": " this"},
        },
        {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "Hello"},
        },
        {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": " world"},
        },
    ]


def test_segment_output_streams_once_and_omits_reply_handles() -> None:
    translator = AcpTranslator()
    reply = ReplySegment(data={"id": str(uuid7())})
    heading = MarkdownSegment(data={"text": "**Answer**\n"})
    events: list[WireEvent] = [
        ResultSegmentEvent(segment=reply),
        ResultSegmentEvent(segment=heading),
        ResultTextDeltaEvent(delta="Hello "),
        ResultTextDeltaEvent(delta="world"),
        RunResultEvent(
            output=[reply, heading, TextSegment(data={"text": "Hello world"})],
            usage=RunUsage(),
        ),
    ]
    updates = [update for event in events for update in translator.translate(event)]

    assert len(updates) == 3
    assert [
        update.content.text
        for update in updates
        if isinstance(update, schema.AgentMessageChunk)
        and isinstance(update.content, schema.TextContentBlock)
    ] == ["**Answer**\n", "Hello ", "world"]


@pytest.mark.parametrize(
    "output",
    [
        "Final answer",
        [
            ReplySegment(data={"id": "reply"}),
            TextSegment(data={"text": "Final answer"}),
        ],
    ],
)
def test_nonstreaming_answer_after_thinking_and_empty_text_is_delivered_once(
    output: str | list[MessageSegment],
) -> None:
    translator = AcpTranslator()
    translator.translate(PartStartEvent(index=0, part=ThinkingPart(content="Thinking")))
    assert (
        translator.translate(PartStartEvent(index=1, part=TextPart(content=""))) == []
    )
    result = RunResultEvent(output=output, usage=RunUsage())

    updates = translator.translate(result)

    assert len(updates) == 1
    assert isinstance(updates[0], schema.AgentMessageChunk)
    assert isinstance(updates[0].content, schema.TextContentBlock)
    assert updates[0].content.text == "Final answer"
    assert translator.translate(result) == []


def test_run_start_resets_answer_tracking_but_preserves_announced_tool_ids() -> None:
    translator = AcpTranslator()
    call = FunctionToolCallEvent(
        part=ToolCallPart("lookup", {"query": "ACP"}, tool_call_id="call-1")
    )
    assert len(translator.translate(call)) == 1
    translator.translate(ResultTextDeltaEvent(delta="Earlier response"))

    assert (
        translator.translate(
            RunStartedEvent(
                address=ChannelAddress("acp", "thread", "user", "user", "session")
            )
        )
        == []
    )

    resumed = translator.translate(call)
    assert len(resumed) == 1
    assert isinstance(resumed[0], schema.ToolCallProgress)
    assert resumed[0].tool_call_id == "call-1"
    assert resumed[0].status == "in_progress"
    assert (
        len(
            translator.translate(
                RunResultEvent(output="Resumed answer", usage=RunUsage())
            )
        )
        == 1
    )


def test_tool_call_and_result_preserve_ids_and_structured_payloads() -> None:
    translator = AcpTranslator()
    part = ToolCallPart("lookup", {"query": "ACP"}, tool_call_id="call-1")
    assert translator.translate(PartStartEvent(index=0, part=part)) == []
    call = FunctionToolCallEvent(part=part)
    updates = translator.translate(call)

    assert len(updates) == 1
    update = updates[0]
    assert isinstance(update, schema.ToolCallStart)
    assert update.tool_call_id == "call-1"
    assert update.title == "lookup"
    assert update.status == "in_progress"
    assert update.raw_input == {"query": "ACP"}
    resumed = translator.translate(call)
    assert len(resumed) == 1
    assert isinstance(resumed[0], schema.ToolCallProgress)
    assert resumed[0].tool_call_id == "call-1"
    assert resumed[0].status == "in_progress"

    result = translator.translate(
        FunctionToolResultEvent(
            part=ToolReturnPart("lookup", {"hits": [1, 2]}, tool_call_id="call-1")
        )
    )[0]

    assert isinstance(result, schema.ToolCallProgress)
    assert result.tool_call_id == "call-1"
    assert result.status == "completed"
    assert result.raw_output == {"hits": [1, 2]}


@pytest.mark.parametrize("outcome", ["failed", "denied", "interrupted"])
def test_unsuccessful_tool_results_are_not_reported_as_completed(
    outcome: Literal["failed", "denied", "interrupted"],
) -> None:
    translator = AcpTranslator()
    result = translator.translate(
        FunctionToolResultEvent(
            part=ToolReturnPart(
                "lookup", "Could not finish", tool_call_id="call-1", outcome=outcome
            )
        )
    )[0]

    assert isinstance(result, schema.ToolCallProgress)
    assert result.status == "failed"
    assert result.raw_output == "Could not finish"


def test_retry_is_a_failed_tool_update_and_does_not_hide_the_next_answer() -> None:
    translator = AcpTranslator()
    translator.translate(ResultTextDeltaEvent(delta="Looking that up"))
    part = ToolReturnPart(
        "lookup", "Query required", tool_call_id="call-1", outcome="retried"
    )

    result = translator.translate(FunctionToolResultEvent(part=part))[0]

    assert isinstance(result, schema.ToolCallProgress)
    assert result.status == "failed"
    assert result.raw_output == part.content
    assert (
        len(
            translator.translate(
                RunResultEvent(output="Here is the answer", usage=RunUsage())
            )
        )
        == 1
    )


def test_output_tools_and_control_events_do_not_become_tool_activity_or_answers() -> (
    None
):
    translator = AcpTranslator()
    events: list[WireEvent] = [
        OutputToolCallEvent(
            part=ToolCallPart("final_result", {}, tool_call_id="output-1")
        ),
        OutputToolResultEvent(
            part=ToolReturnPart("final_result", "Answer", tool_call_id="output-1")
        ),
        ActionBatchEvent(batch_id=str(uuid7())),
        ReflexAsleepEvent(),
    ]

    assert [update for event in events for update in translator.translate(event)] == []
    assert (
        len(translator.translate(RunResultEvent(output="Answer", usage=RunUsage())))
        == 1
    )


@pytest.mark.parametrize("text", ["a" * 100_000, '你好🐙\n"\\' * 10_000])
@pytest.mark.parametrize("thought", [False, True])
def test_large_text_fits_serialized_acp_notifications_without_losing_content(
    text: str,
    thought: bool,
) -> None:
    translator = AcpTranslator()
    event = PartStartEvent(
        index=0, part=ThinkingPart(content=text) if thought else TextPart(content=text)
    )
    updates = translator.translate(event)
    received: list[str] = []
    session_id = str(uuid7())

    assert len(updates) > 1
    for update in updates:
        notification = schema.SessionNotification(session_id=session_id, update=update)
        wire = json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": notification.model_dump(
                    mode="json", by_alias=True, exclude_none=True
                ),
            }
        )
        assert len(wire.encode()) < 64 * 1024
        parsed = schema.SessionNotification.model_validate_json(
            notification.model_dump_json(by_alias=True)
        )
        assert isinstance(
            parsed.update, schema.AgentMessageChunk | schema.AgentThoughtChunk
        )
        assert isinstance(parsed.update.content, schema.TextContentBlock)
        received.append(parsed.update.content.text)
    assert "".join(received) == text


@pytest.mark.parametrize("call", [False, True])
def test_large_tool_payload_is_explicitly_bounded_without_mutating_the_event(
    call: bool,
) -> None:
    translator = AcpTranslator()
    payload = {"text": '🐙"\\' * 20_000}
    part = (
        ToolCallPart("lookup", payload, tool_call_id="call-1")
        if call
        else ToolReturnPart("lookup", payload, tool_call_id="call-1")
    )
    event = (
        FunctionToolCallEvent(part=part)
        if isinstance(part, ToolCallPart)
        else FunctionToolResultEvent(part=part)
    )
    update = translator.translate(event)[0]
    assert isinstance(update, schema.ToolCallStart | schema.ToolCallProgress)
    rendered = (
        update.raw_input
        if isinstance(update, schema.ToolCallStart)
        else update.raw_output
    )

    assert isinstance(rendered, dict)
    assert rendered["truncated"] is True
    assert rendered["original_length"] == len(json.dumps(payload))
    assert "preview" in rendered
    assert (part.args if isinstance(part, ToolCallPart) else part.content) == payload
    notification = schema.SessionNotification(session_id=str(uuid7()), update=update)
    assert (
        len(json.dumps(notification.model_dump(mode="json", by_alias=True)).encode())
        < 64 * 1024
    )


def test_tool_payload_serializes_models_and_binary_data() -> None:
    class Result(BaseModel):
        model_config = ConfigDict(ser_json_bytes="base64")

        data: bytes

    translator = AcpTranslator()
    update = translator.translate(
        FunctionToolResultEvent(
            part=ToolReturnPart(
                "lookup", Result(data=b"\x00\xff"), tool_call_id="call-1"
            )
        )
    )[0]

    assert isinstance(update, schema.ToolCallProgress)
    assert update.raw_output == {"data": "AP8="}

    binary_update = translator.translate(
        FunctionToolResultEvent(
            part=ToolReturnPart("lookup", b"\x00\xff", tool_call_id="call-2")
        )
    )[0]

    assert isinstance(binary_update, schema.ToolCallProgress)
    assert binary_update.raw_output == "AP8="


@pytest.mark.parametrize(
    "event",
    [
        ReflexAwakeEvent(),
        RunActivityChangedEvent(activity="thinking", display_text="Pondering"),
        RunEndedEvent(),
    ],
)
def test_general_activity_does_not_fabricate_acp_thoughts_or_answers(
    event: WireEvent,
) -> None:
    assert AcpTranslator().translate(event) == []
