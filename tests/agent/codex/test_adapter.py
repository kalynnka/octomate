from __future__ import annotations

from typing import cast

import pytest
from openai_codex.generated.v2_all import (
    AgentMessageDeltaNotification,
    CommandExecutionOutputDeltaNotification,
    CommandExecutionStatus,
    ErrorNotification,
    FileChangeOutputDeltaNotification,
    FileChangePatchUpdatedNotification,
    FileChangeThreadItem,
    ItemCompletedNotification,
    ItemStartedNotification,
    McpToolCallProgressNotification,
    MessagePhase,
    PlanDeltaNotification,
    ReasoningSummaryTextDeltaNotification,
    ReasoningTextDeltaNotification,
    ThreadItem,
    ThreadTokenUsage,
    ThreadTokenUsageUpdatedNotification,
    TokenUsageBreakdown,
    Turn,
    TurnCompletedNotification,
    TurnError,
    TurnItemsView,
    TurnStatus,
)
from openai_codex.models import Notification, NotificationPayload
from pydantic_ai.messages import (
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    ModelRequest,
    ModelResponse,
    NativeToolCallPart,
    NativeToolReturnPart,
    PartDeltaEvent,
    PartEndEvent,
    PartStartEvent,
    TextPart,
    ThinkingPart,
    ThinkingPartDelta,
    ToolReturnPart,
    UserPromptPart,
)

from octomate.events import RunActivityChangedEvent, StreamEvents
from octomate.tentacles.codex.adapter import CodexRunAccumulator, map_usage
from octomate.tentacles.feelers.output import render_stream_event_delta
from octomate.types.json import JsonObject


def notification(method: str, payload: NotificationPayload) -> Notification:
    return Notification(method=method, payload=payload)


def command_item(
    *,
    status: CommandExecutionStatus,
    aggregated_output: str | None = None,
    exit_code: int | None = None,
    command_actions: list[JsonObject] | None = None,
) -> ThreadItem:
    return ThreadItem.model_validate(
        {
            "id": "cmd-1",
            "command": "pytest",
            "commandActions": command_actions or [],
            "cwd": "/repo",
            "status": status.value,
            "aggregatedOutput": aggregated_output,
            "exitCode": exit_code,
            "type": "commandExecution",
        }
    )


def file_change_item(*, status: str = "completed") -> ThreadItem:
    return ThreadItem.model_validate(
        {
            "id": "file-1",
            "changes": [
                {
                    "diff": "--- a/app.py\n+++ b/app.py\n@@\n-pass\n+print('ok')\n",
                    "kind": {"type": "update"},
                    "path": "app.py",
                }
            ],
            "status": status,
            "type": "fileChange",
        }
    )


def mcp_item(*, status: str = "completed") -> ThreadItem:
    return ThreadItem.model_validate(
        {
            "id": "mcp-1",
            "arguments": {"issue": 1},
            "result": {
                "content": [{"type": "text", "text": "ok"}],
                "structuredContent": {"ok": True},
            },
            "server": "github",
            "status": status,
            "tool": "issue_get",
            "type": "mcpToolCall",
        }
    )


def dynamic_tool_item(*, status: str = "completed") -> ThreadItem:
    return ThreadItem.model_validate(
        {
            "id": "dynamic-1",
            "arguments": {"path": "app.py"},
            "status": status,
            "success": status == "completed",
            "tool": "read_file",
            "type": "dynamicToolCall",
        }
    )


def web_search_item() -> ThreadItem:
    return ThreadItem.model_validate(
        {
            "id": "web-1",
            "query": "codex sdk",
            "action": {"query": "codex sdk", "type": "search"},
            "type": "webSearch",
        }
    )


def plan_item(text: str) -> ThreadItem:
    return ThreadItem.model_validate(
        {
            "id": "plan-1",
            "text": text,
            "type": "plan",
        }
    )


def token_breakdown(
    *, input_tokens: int, output_tokens: int, cached_input_tokens: int = 0
) -> TokenUsageBreakdown:
    return TokenUsageBreakdown(
        cached_input_tokens=cached_input_tokens,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        reasoning_output_tokens=3,
        total_tokens=input_tokens + output_tokens,
    )


@pytest.mark.parametrize("phase", [MessagePhase.commentary, MessagePhase.final_answer])
def test_adapter_maps_prompt_and_text_delta_to_messages_and_events(
    phase: MessagePhase,
) -> None:
    acc = CodexRunAccumulator()
    acc.begin("fix the test")

    events = list(
        acc.consume(
            notification(
                "item/agentMessage/delta",
                AgentMessageDeltaNotification(
                    delta="found ",
                    item_id="msg-1",
                    thread_id="thread-1",
                    turn_id="turn-1",
                ),
            )
        )
    )
    events += list(
        acc.consume(
            notification(
                "item/agentMessage/delta",
                AgentMessageDeltaNotification(
                    delta="it",
                    item_id="msg-1",
                    thread_id="thread-1",
                    turn_id="turn-1",
                ),
            )
        )
    )
    events += list(
        acc.consume(
            notification(
                "item/completed",
                ItemCompletedNotification(
                    completed_at_ms=1,
                    item=ThreadItem.model_validate(
                        {
                            "id": "msg-1",
                            "phase": phase.value,
                            "text": "found it",
                            "type": "agentMessage",
                        }
                    ),
                    thread_id="thread-1",
                    turn_id="turn-1",
                ),
            )
        )
    )

    assert [type(event) for event in events] == [
        PartStartEvent,
        PartDeltaEvent,
        PartDeltaEvent,
        PartEndEvent,
    ]
    assert [type(message) for message in acc.messages] == [ModelRequest, ModelResponse]

    request = acc.messages[0]
    assert isinstance(request, ModelRequest)
    assert isinstance(request.parts[0], UserPromptPart)
    assert request.parts[0].content == "fix the test"

    response = acc.messages[1]
    assert isinstance(response, ModelResponse)
    text = response.parts[0]
    assert isinstance(text, TextPart)
    assert text.content == "found it"
    assert response.metadata is not None
    assert response.metadata["source"] == "codex"
    assert acc.result_text == "found it"


@pytest.mark.parametrize(
    "payload",
    [
        AgentMessageDeltaNotification(
            delta="I", item_id="text", thread_id="thread", turn_id="turn"
        ),
        ReasoningTextDeltaNotification(
            delta="I",
            content_index=0,
            item_id="thinking",
            thread_id="thread",
            turn_id="turn",
        ),
        PlanDeltaNotification(
            delta="I", item_id="plan", thread_id="thread", turn_id="turn"
        ),
    ],
)
def test_buffered_stream_start_does_not_repeat_the_first_delta(
    payload: AgentMessageDeltaNotification
    | ReasoningTextDeltaNotification
    | PlanDeltaNotification,
) -> None:
    acc = CodexRunAccumulator()
    # A channel queues the events before serializing them, so earlier events
    # must retain their contents after the accumulator consumes further deltas.
    events = list(acc.consume(notification("delta", payload)))
    events += list(
        acc.consume(notification("delta", payload.model_copy(update={"delta": "'ll"})))
    )
    start, first, second = events
    assert isinstance(start, PartStartEvent)
    assert isinstance(start.part, (TextPart, ThinkingPart))
    assert isinstance(first, PartDeltaEvent)
    assert isinstance(second, PartDeltaEvent)
    assert start.part.content == ""
    state = (
        acc.reasoning_parts[payload.item_id, False]
        if isinstance(payload, ReasoningTextDeltaNotification)
        else acc.streaming_parts[payload.item_id]
    )
    assert state.part.content == "I'll"
    rendered = "".join(
        delta.text
        for event in events
        if isinstance(event, (PartStartEvent, PartDeltaEvent))
        and (delta := render_stream_event_delta(event)) is not None
    )
    assert rendered == "I'll"


def test_adapter_maps_reasoning_delta_to_thinking_part() -> None:
    acc = CodexRunAccumulator()

    events = list(
        acc.consume(
            notification(
                "item/reasoning/delta",
                ReasoningTextDeltaNotification(
                    content_index=0,
                    delta="checking",
                    item_id="reasoning-1",
                    thread_id="thread-1",
                    turn_id="turn-1",
                ),
            )
        )
    )
    events += list(
        acc.consume(
            notification(
                "item/completed",
                ItemCompletedNotification(
                    completed_at_ms=1,
                    item=ThreadItem.model_validate(
                        {
                            "id": "reasoning-1",
                            "content": ["checking"],
                            "summary": [],
                            "type": "reasoning",
                        }
                    ),
                    thread_id="thread-1",
                    turn_id="turn-1",
                ),
            )
        )
    )

    assert [type(event) for event in events] == [
        PartStartEvent,
        PartDeltaEvent,
        PartEndEvent,
    ]
    [response] = acc.messages
    assert isinstance(response, ModelResponse)
    thinking = response.parts[0]
    assert isinstance(thinking, ThinkingPart)
    assert thinking.content == "checking"
    assert thinking.provider_details == {"reasoning_format": "reasoning"}


@pytest.mark.parametrize("streaming", [False, True])
def test_reasoning_summaries_stay_separate_from_raw_reasoning(streaming: bool) -> None:
    acc = CodexRunAccumulator()
    events: list[StreamEvents[str]] = []
    if streaming:
        deltas = [
            ReasoningTextDeltaNotification(
                content_index=0,
                delta="Detailed reasoning",
                item_id="r",
                thread_id="t",
                turn_id="turn",
            ),
            ReasoningSummaryTextDeltaNotification(
                summary_index=0,
                delta="**Checking**",
                item_id="r",
                thread_id="t",
                turn_id="turn",
            ),
            ReasoningSummaryTextDeltaNotification(
                summary_index=1,
                delta="A summary",
                item_id="r",
                thread_id="t",
                turn_id="turn",
            ),
        ]
        for delta in deltas:
            events.extend(acc.consume(notification("delta", delta)))
    events.extend(
        acc.consume(
            notification(
                "item/completed",
                ItemCompletedNotification(
                    completed_at_ms=1,
                    thread_id="t",
                    turn_id="turn",
                    item=ThreadItem.model_validate(
                        {
                            "type": "reasoning",
                            "id": "r",
                            "content": ["Detailed reasoning"],
                            "summary": ["**Checking**", "A summary"],
                        }
                    ),
                ),
            )
        )
    )
    completed = [event.part for event in events if isinstance(event, PartEndEvent)]
    assert len(completed) == 2
    assert all(isinstance(part, ThinkingPart) for part in completed)
    assert [part.content for part in completed if isinstance(part, ThinkingPart)] == [
        "Detailed reasoning",
        "**Checking**\n\nA summary",
    ]
    assert [
        part.provider_details for part in completed if isinstance(part, ThinkingPart)
    ] == [
        {"reasoning_format": "reasoning"},
        {"reasoning_format": "summary"},
    ]
    assert [
        message.parts[0]
        for message in acc.messages
        if isinstance(message, ModelResponse)
    ] == completed
    if streaming:
        summary_deltas = [
            event.delta.content_delta
            for event in events
            if isinstance(event, PartDeltaEvent)
            and isinstance(event.delta, ThinkingPartDelta)
        ]
        assert summary_deltas == ["Detailed reasoning", "**Checking**", "\n\nA summary"]


def test_adapter_suppresses_empty_reasoning_item() -> None:
    acc = CodexRunAccumulator()

    # Codex often emits a reasoning item with no text (summaries off / short turn).
    events = list(
        acc.consume(
            notification(
                "item/completed",
                ItemCompletedNotification(
                    completed_at_ms=1,
                    item=ThreadItem.model_validate(
                        {
                            "id": "reasoning-1",
                            "content": [],
                            "summary": [],
                            "type": "reasoning",
                        }
                    ),
                    thread_id="thread-1",
                    turn_id="turn-1",
                ),
            )
        )
    )

    # No thinking part is emitted or persisted for an empty reasoning item.
    assert events == []
    assert acc.messages == []


@pytest.mark.parametrize(
    "actions",
    [
        [],
        [
            {
                "type": "read",
                "command": "cat app.py",
                "name": "app.py",
                "path": "/repo/app.py",
            }
        ],
    ],
)
def test_adapter_maps_command_item_to_native_tool_parts(
    actions: list[JsonObject],
) -> None:
    acc = CodexRunAccumulator()

    events = list(
        acc.consume(
            notification(
                "item/started",
                ItemStartedNotification(
                    item=command_item(
                        status=CommandExecutionStatus.in_progress,
                        command_actions=actions,
                    ),
                    started_at_ms=1,
                    thread_id="thread-1",
                    turn_id="turn-1",
                ),
            )
        )
    )
    events += list(
        acc.consume(
            notification(
                "item/commandExecution/outputDelta",
                CommandExecutionOutputDeltaNotification(
                    delta="ok",
                    item_id="cmd-1",
                    thread_id="thread-1",
                    turn_id="turn-1",
                ),
            )
        )
    )
    events += list(
        acc.consume(
            notification(
                "item/completed",
                ItemCompletedNotification(
                    completed_at_ms=2,
                    item=command_item(
                        status=CommandExecutionStatus.completed,
                        aggregated_output="ok",
                        exit_code=0,
                    ),
                    thread_id="thread-1",
                    turn_id="turn-1",
                ),
            )
        )
    )

    assert [type(event) for event in events] == [
        FunctionToolCallEvent,
        FunctionToolResultEvent,
    ]
    call = events[0]
    assert isinstance(call, FunctionToolCallEvent)
    assert call.part.args_as_dict()["commandActions"] == actions
    result = events[1]
    assert isinstance(result, FunctionToolResultEvent)
    assert isinstance(result.part, ToolReturnPart)
    assert result.part.content == "ok"
    assert result.part.outcome == "success"

    [response] = acc.messages
    assert isinstance(response, ModelResponse)
    native_call, native_return = response.parts
    assert isinstance(native_call, NativeToolCallPart)
    assert native_call.tool_name == "codex_command_execution"
    assert native_call.args_as_dict() == {
        "command": "pytest",
        "cwd": "/repo",
        "status": "inProgress",
        "commandActions": actions,
    }
    assert isinstance(native_return, NativeToolReturnPart)
    assert native_return.content == "ok"
    assert native_return.outcome == "success"


def test_adapter_maps_file_change_item_to_native_tool_parts() -> None:
    acc = CodexRunAccumulator()

    events = list(
        acc.consume(
            notification(
                "item/started",
                ItemStartedNotification(
                    item=file_change_item(status="inProgress"),
                    started_at_ms=1,
                    thread_id="thread-1",
                    turn_id="turn-1",
                ),
            )
        )
    )
    list(
        acc.consume(
            notification(
                "item/fileChange/outputDelta",
                FileChangeOutputDeltaNotification(
                    delta="patch applied",
                    item_id="file-1",
                    thread_id="thread-1",
                    turn_id="turn-1",
                ),
            )
        )
    )
    list(
        acc.consume(
            notification(
                "item/fileChange/patchUpdated",
                cast(
                    NotificationPayload,
                    FileChangePatchUpdatedNotification(
                        changes=cast(
                            FileChangeThreadItem, file_change_item().root
                        ).changes,
                        item_id="file-1",
                        thread_id="thread-1",
                        turn_id="turn-1",
                    ),
                ),
            )
        )
    )
    events += list(
        acc.consume(
            notification(
                "item/completed",
                ItemCompletedNotification(
                    completed_at_ms=2,
                    item=file_change_item(),
                    thread_id="thread-1",
                    turn_id="turn-1",
                ),
            )
        )
    )

    assert [type(event) for event in events] == [
        FunctionToolCallEvent,
        FunctionToolResultEvent,
    ]
    [response] = acc.messages
    native_call, native_return = response.parts
    assert isinstance(native_call, NativeToolCallPart)
    assert native_call.tool_name == "codex_file_change"
    assert isinstance(native_return, NativeToolReturnPart)
    assert native_return.content == "patch applied"
    assert native_return.outcome == "success"


def test_adapter_maps_mcp_and_web_search_items_to_native_tools() -> None:
    acc = CodexRunAccumulator()

    mcp_events = list(
        acc.consume(
            notification(
                "item/started",
                ItemStartedNotification(
                    item=mcp_item(status="inProgress"),
                    started_at_ms=1,
                    thread_id="thread-1",
                    turn_id="turn-1",
                ),
            )
        )
    )
    list(
        acc.consume(
            notification(
                "item/mcpToolCall/progress",
                McpToolCallProgressNotification(
                    item_id="mcp-1",
                    message="reading",
                    thread_id="thread-1",
                    turn_id="turn-1",
                ),
            )
        )
    )
    mcp_events += list(
        acc.consume(
            notification(
                "item/completed",
                ItemCompletedNotification(
                    completed_at_ms=2,
                    item=mcp_item(),
                    thread_id="thread-1",
                    turn_id="turn-1",
                ),
            )
        )
    )
    web_events = list(
        acc.consume(
            notification(
                "item/completed",
                ItemCompletedNotification(
                    completed_at_ms=3,
                    item=web_search_item(),
                    thread_id="thread-1",
                    turn_id="turn-1",
                ),
            )
        )
    )

    assert [type(event) for event in mcp_events] == [
        FunctionToolCallEvent,
        FunctionToolResultEvent,
    ]
    assert [type(event) for event in web_events] == [
        FunctionToolCallEvent,
        FunctionToolResultEvent,
    ]
    mcp_response, web_response = acc.messages
    mcp_call, mcp_return = mcp_response.parts
    assert isinstance(mcp_call, NativeToolCallPart)
    assert mcp_call.tool_name == "codex_mcp_tool_call"
    assert isinstance(mcp_return, NativeToolReturnPart)
    assert mcp_return.content == "reading"
    web_call, web_return = web_response.parts
    assert isinstance(web_call, NativeToolCallPart)
    assert web_call.tool_name == "codex_web_search"
    assert isinstance(web_return, NativeToolReturnPart)
    assert web_return.outcome == "success"


def test_adapter_maps_dynamic_tool_items_to_native_tools() -> None:
    acc = CodexRunAccumulator()

    events = list(
        acc.consume(
            notification(
                "item/started",
                ItemStartedNotification(
                    item=dynamic_tool_item(status="inProgress"),
                    started_at_ms=1,
                    thread_id="thread-1",
                    turn_id="turn-1",
                ),
            )
        )
    )
    events += list(
        acc.consume(
            notification(
                "item/completed",
                ItemCompletedNotification(
                    completed_at_ms=2,
                    item=dynamic_tool_item(),
                    thread_id="thread-1",
                    turn_id="turn-1",
                ),
            )
        )
    )

    assert [type(event) for event in events] == [
        FunctionToolCallEvent,
        FunctionToolResultEvent,
    ]
    [response] = acc.messages
    dynamic_call, dynamic_return = response.parts
    assert isinstance(dynamic_call, NativeToolCallPart)
    assert dynamic_call.tool_name == "codex_dynamic_tool_call"
    assert isinstance(dynamic_return, NativeToolReturnPart)
    assert dynamic_return.outcome == "success"


def test_adapter_maps_plan_delta_to_text_part() -> None:
    acc = CodexRunAccumulator()

    events = list(
        acc.consume(
            notification(
                "item/plan/delta",
                PlanDeltaNotification(
                    delta="1. inspect",
                    item_id="plan-1",
                    thread_id="thread-1",
                    turn_id="turn-1",
                ),
            )
        )
    )
    events += list(
        acc.consume(
            notification(
                "item/completed",
                ItemCompletedNotification(
                    completed_at_ms=1,
                    item=plan_item("1. inspect\n2. patch"),
                    thread_id="thread-1",
                    turn_id="turn-1",
                ),
            )
        )
    )

    assert [type(event) for event in events] == [
        PartStartEvent,
        PartDeltaEvent,
        PartEndEvent,
    ]
    [response] = acc.messages
    text = response.parts[0]
    assert isinstance(text, TextPart)
    assert text.content == "1. inspect\n2. patch"


@pytest.mark.parametrize("initial", ["", "1. "])
def test_buffered_plan_item_start_does_not_repeat_deltas(initial: str) -> None:
    acc = CodexRunAccumulator()
    events = list(
        acc.consume(
            notification(
                "item/started",
                ItemStartedNotification(
                    item=plan_item(initial),
                    started_at_ms=1,
                    thread_id="thread-1",
                    turn_id="turn-1",
                ),
            )
        )
    )
    events += list(
        acc.consume(
            notification(
                "item/plan/delta",
                PlanDeltaNotification(
                    delta="Check again",
                    item_id="plan-1",
                    thread_id="thread-1",
                    turn_id="turn-1",
                ),
            )
        )
    )
    rendered = "".join(
        delta.text
        for event in events
        if isinstance(event, (PartStartEvent, PartDeltaEvent))
        and (delta := render_stream_event_delta(event)) is not None
    )
    assert rendered == initial + "Check again"


def test_adapter_does_not_render_message_items_as_tools() -> None:
    acc = CodexRunAccumulator()
    acc.begin("say hi")
    user_item = ThreadItem.model_validate(
        {
            "id": "um-1",
            "type": "userMessage",
            "content": [{"type": "text", "text": "say hi"}],
        }
    )

    events = list(
        acc.consume(
            notification(
                "item/started",
                ItemStartedNotification(
                    item=user_item,
                    started_at_ms=1,
                    thread_id="thread-1",
                    turn_id="turn-1",
                ),
            )
        )
    )
    events += list(
        acc.consume(
            notification(
                "item/completed",
                ItemCompletedNotification(
                    completed_at_ms=2,
                    item=user_item,
                    thread_id="thread-1",
                    turn_id="turn-1",
                ),
            )
        )
    )

    # A user-message item is content, not a tool: no tool call/return events fire,
    # and no tool parts are persisted for it.
    assert not [
        event
        for event in events
        if isinstance(event, (FunctionToolCallEvent, FunctionToolResultEvent))
    ]
    assert all(
        not isinstance(part, (NativeToolCallPart, NativeToolReturnPart))
        for message in acc.messages
        for part in message.parts
    )
    # Only the prompt from begin() is recorded; the echo adds no response message.
    assert [m for m in acc.messages if isinstance(m, ModelRequest)]
    assert not [m for m in acc.messages if isinstance(m, ModelResponse)]


@pytest.mark.parametrize("window", [None, 0, 200000])
def test_adapter_maps_usage_and_turn_completion(window: int | None) -> None:
    acc = CodexRunAccumulator()

    list(
        acc.consume(
            notification(
                "thread/tokenUsage/updated",
                ThreadTokenUsageUpdatedNotification(
                    thread_id="thread-1",
                    turn_id="turn-1",
                    token_usage=ThreadTokenUsage(
                        last=token_breakdown(
                            input_tokens=11,
                            output_tokens=7,
                            cached_input_tokens=5,
                        ),
                        total=token_breakdown(input_tokens=11, output_tokens=7),
                        model_context_window=window,
                    ),
                ),
            )
        )
    )
    list(
        acc.consume(
            notification(
                "turn/completed",
                TurnCompletedNotification(
                    thread_id="thread-1",
                    turn=Turn(
                        id="turn-1",
                        items=[],
                        items_view=TurnItemsView.full,
                        status=TurnStatus.completed,
                    ),
                ),
            )
        )
    )

    assert acc.thread_id == "thread-1"
    assert acc.turn_id == "turn-1"
    assert acc.turn_status == TurnStatus.completed
    assert acc.usage.requests == 1
    assert acc.usage.input_tokens == 11
    assert acc.usage.output_tokens == 7
    assert acc.usage.cache_read_tokens == 5
    assert acc.context_window == (window or None)
    assert acc.context_used == 11
    expected = {
        "reasoning_output_tokens": 3,
        "total_tokens": 18,
    }
    if window is not None:
        expected["model_context_window"] = window
    assert acc.usage.details == expected


def test_adapter_attaches_usage_and_finish_reason_to_last_response() -> None:
    acc = CodexRunAccumulator()
    list(
        acc.consume(
            notification(
                "item/completed",
                ItemCompletedNotification(
                    completed_at_ms=1,
                    item=ThreadItem.model_validate(
                        {
                            "id": "msg-1",
                            "phase": MessagePhase.final_answer.value,
                            "text": "done",
                            "type": "agentMessage",
                        }
                    ),
                    thread_id="thread-1",
                    turn_id="turn-1",
                ),
            )
        )
    )
    list(
        acc.consume(
            notification(
                "thread/tokenUsage/updated",
                ThreadTokenUsageUpdatedNotification(
                    thread_id="thread-1",
                    turn_id="turn-1",
                    token_usage=ThreadTokenUsage(
                        last=token_breakdown(input_tokens=3, output_tokens=4),
                        total=token_breakdown(input_tokens=3, output_tokens=4),
                    ),
                ),
            )
        )
    )
    list(
        acc.consume(
            notification(
                "turn/completed",
                TurnCompletedNotification(
                    thread_id="thread-1",
                    turn=Turn(
                        id="turn-1",
                        items=[],
                        items_view=TurnItemsView.full,
                        status=TurnStatus.completed,
                    ),
                ),
            )
        )
    )

    response = acc.messages[-1]
    assert isinstance(response, ModelResponse)
    assert response.usage.input_tokens == 3
    assert response.finish_reason == "stop"
    assert response.provider_details == {"turn_status": "completed"}


@pytest.mark.parametrize("completed_error", [True, False])
def test_adapter_streams_and_persists_failed_turn_without_response_items(
    completed_error: bool,
) -> None:
    acc = CodexRunAccumulator()

    list(
        acc.consume(
            notification(
                "error",
                ErrorNotification(
                    error=TurnError(message="boom"),
                    thread_id="thread-1",
                    turn_id="turn-1",
                    will_retry=False,
                ),
            )
        )
    )
    events = list(
        acc.consume(
            notification(
                "turn/completed",
                TurnCompletedNotification(
                    thread_id="thread-1",
                    turn=Turn(
                        id="turn-1",
                        error=TurnError(message="boom") if completed_error else None,
                        items=[],
                        items_view=TurnItemsView.full,
                        status=TurnStatus.failed,
                    ),
                ),
            )
        )
    )

    [response] = acc.messages
    assert isinstance(response, ModelResponse)
    assert response.finish_reason == "error"
    assert response.provider_details == (
        {"turn_status": "failed", "error": "boom"}
        if completed_error
        else {"turn_status": "failed"}
    )
    text = response.parts[0]
    assert isinstance(text, TextPart)
    assert text.content == "boom"
    assert events == [
        PartStartEvent(index=0, part=text),
        PartEndEvent(index=0, part=text),
    ]


def test_map_usage_uses_last_usage_snapshot() -> None:
    usage = map_usage(
        ThreadTokenUsage(
            last=token_breakdown(input_tokens=2, output_tokens=1),
            total=token_breakdown(input_tokens=99, output_tokens=99),
        )
    )

    assert usage.input_tokens == 2
    assert usage.output_tokens == 1


def test_compaction_items_emit_activity_without_fabricating_tools() -> None:
    acc = CodexRunAccumulator()
    item = ThreadItem.model_validate({"id": "compact-1", "type": "contextCompaction"})
    started = notification(
        "item/started",
        ItemStartedNotification(
            item=item, started_at_ms=1, thread_id="thread-1", turn_id="turn-1"
        ),
    )
    ended = notification(
        "item/completed",
        ItemCompletedNotification(
            item=item, completed_at_ms=2, thread_id="thread-1", turn_id="turn-1"
        ),
    )

    assert list(acc.consume(started)) == [
        RunActivityChangedEvent(activity="compacting", display_text=None)
    ]
    assert list(acc.consume(ended)) == [
        RunActivityChangedEvent(activity="working", display_text=None)
    ]
    assert acc.messages == []
    assert acc.native_tools == {}
    for event, method in zip(
        acc.pending_events, ["item/started", "item/completed"], strict=True
    ):
        assert isinstance(event, dict)
        assert event["method"] == method
