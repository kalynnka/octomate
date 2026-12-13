from __future__ import annotations

import base64
import logging
from typing import Literal

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    ServerToolResultBlock,
    ServerToolUseBlock,
    StreamEvent,
    SystemMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from claude_agent_sdk._internal.message_parser import parse_message
from pydantic import ValidationError
from pydantic_ai.messages import (
    BinaryContent,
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
    TextPartDelta,
    ThinkingPart,
    ThinkingPartDelta,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate.events import RunActivityChangedEvent, TodoSnapshotEvent
from octomate.managers.conversation import ConversationManager
from octomate.tentacles.claude.adapter import (
    ClaudeRunAccumulator,
    map_usage,
    normalize_tool_result_content,
)
from octomate.tentacles.feelers.output import render_stream_event_delta
from octomate.types.json import JsonObject
from tests.support.managers import a_thread


def test_adapter_maps_a_full_turn_to_messages_and_events() -> None:
    acc = ClaudeRunAccumulator()
    acc.begin("find the bug")

    events = list(
        acc.consume(
            AssistantMessage(
                content=[
                    ThinkingBlock(thinking="let me look", signature="sig"),
                    TextBlock(text="checking auth.py"),
                    ToolUseBlock(id="t1", name="Read", input={"file_path": "auth.py"}),
                ],
                model="claude-opus-4-8",
            )
        )
    )
    events += list(
        acc.consume(
            UserMessage(
                content=[ToolResultBlock(tool_use_id="t1", content="def login(): ...")]
            )
        )
    )
    events += list(
        acc.consume(AssistantMessage(content=[TextBlock(text="found it")], model="m"))
    )
    events += list(
        acc.consume(
            ResultMessage(
                subtype="success",
                duration_ms=1,
                duration_api_ms=1,
                is_error=False,
                num_turns=1,
                session_id="sess-1",
                result="found it",
            )
        )
    )

    # Live events for the channel feelers: thinking + text are start/end pairs,
    # tools are single call/result events.
    assert [type(e) for e in events] == [
        PartStartEvent,
        PartEndEvent,
        PartStartEvent,
        PartEndEvent,
        FunctionToolCallEvent,
        FunctionToolResultEvent,
        PartStartEvent,
        PartEndEvent,
    ]

    # Persisted messages: user prompt, the assistant turn, the tool return, the
    # final assistant text.
    assert [type(m) for m in acc.messages] == [
        ModelRequest,
        ModelResponse,
        ModelRequest,
        ModelResponse,
    ]
    prompt = acc.messages[0]
    assert isinstance(prompt, ModelRequest)
    assert isinstance(prompt.parts[0], UserPromptPart)
    assert prompt.parts[0].content == "find the bug"

    turn = acc.messages[1]
    assert isinstance(turn, ModelResponse)
    assert [type(p) for p in turn.parts] == [ThinkingPart, TextPart, ToolCallPart]
    assert turn.model_name == "claude-opus-4-8"
    call = turn.parts[2]
    assert isinstance(call, ToolCallPart)
    assert call.tool_name == "Read"
    assert call.tool_call_id == "t1"

    tool_return = acc.messages[2]
    assert isinstance(tool_return, ModelRequest)
    ret = tool_return.parts[0]
    assert isinstance(ret, ToolReturnPart)
    # Tool name is recovered from the call by tool_use_id.
    assert ret.tool_name == "Read"
    assert ret.tool_call_id == "t1"
    assert ret.content == "def login(): ..."

    assert acc.result_text == "found it"
    assert acc.session_id == "sess-1"


async def test_only_confirmed_task_changes_replace_the_display(
    in_memory_engine: AsyncEngine,
) -> None:
    manager = ConversationManager()
    conversation = await manager.ensure(await a_thread(), agent_tentacle_id="claude")
    acc = ClaudeRunAccumulator()

    async def run_tool(
        name: str,
        args: JsonObject,
        result: JsonObject | None = None,
        *,
        failed: bool = False,
    ) -> list[TodoSnapshotEvent]:
        call_id = str(uuid7())
        call = AssistantMessage(
            model="m", content=[ToolUseBlock(id=call_id, name=name, input=args)]
        )
        reply = UserMessage(
            content=[
                ToolResultBlock(tool_use_id=call_id, content="ok", is_error=failed)
            ],
            tool_use_result=result,
        )
        return [
            event
            for message in (call, reply)
            async for event in acc.stream(
                message, conversation=conversation, conversations=manager
            )
            if isinstance(event, TodoSnapshotEvent)
        ]

    assert not await run_tool("ExitPlanMode", {"plan": "- [ ] Build"})
    assert not await run_tool("TaskCreate", {"subject": "Failed"}, failed=True)
    for ref in ("1", "2"):
        [created] = await run_tool(
            "TaskCreate", {"subject": "Task"}, {"task": {"id": ref, "subject": "Task"}}
        )
        assert created.items[-1].ref == ref
    patch: JsonObject = {"taskId": "1", "subject": "Changed", "status": "completed"}
    assert not await run_tool(
        "TaskUpdate", patch, {"taskId": "1", "success": False, "updatedFields": []}
    )
    [renamed] = await run_tool(
        "TaskUpdate",
        patch,
        {"taskId": "1", "success": True, "updatedFields": ["subject"]},
    )
    assert [(item.content, item.status) for item in renamed.items] == [
        ("Changed", "pending"),
        ("Task", "pending"),
    ]
    [removed] = await run_tool(
        "TaskUpdate",
        {"taskId": "1", "status": "deleted"},
        {"taskId": "1", "success": True, "updatedFields": ["deleted"]},
    )
    assert removed.items == renamed.items[1:]
    todos: JsonObject = {
        "todos": [
            {"content": "Build", "status": "in_progress", "activeForm": "Building"}
        ]
    }
    [written] = await run_tool("TodoWrite", todos)
    assert written.items[0].active_form == "Building"
    assert written.items[0].ref is None
    assert not await run_tool("TodoWrite", todos)
    assert not await run_tool("TodoWrite", {"todos": []}, failed=True)
    [cleared] = await run_tool("TodoWrite", todos, {"newTodos": []})
    assert cleared.items == ()


def test_adapter_error_tool_result_becomes_retried_tool_return() -> None:
    acc = ClaudeRunAccumulator()
    list(
        acc.consume(
            AssistantMessage(
                content=[ToolUseBlock(id="t9", name="Bash", input={"command": "x"})],
                model="m",
            )
        )
    )
    events = list(
        acc.consume(
            UserMessage(
                content=[
                    ToolResultBlock(tool_use_id="t9", content="boom", is_error=True)
                ]
            )
        )
    )
    request = acc.messages[-1]
    assert isinstance(request, ModelRequest)
    retry = request.parts[0]
    assert isinstance(retry, ToolReturnPart)
    assert retry.outcome == "retried"
    assert retry.tool_name == "Bash"
    assert retry.content == "boom"
    result = next(
        event for event in events if isinstance(event, FunctionToolResultEvent)
    )
    assert result.part is retry


def test_adapter_build_result_synthesizes_agent_run_result() -> None:
    acc = ClaudeRunAccumulator()
    acc.begin("hi")
    list(acc.consume(AssistantMessage(content=[TextBlock(text="hello")], model="m")))

    result = acc.build_result(run_id="run-1", conversation_id="conv-1")
    assert result.output == "hello"
    assert result.run_id == "run-1"
    assert result.all_messages() == acc.messages


def test_adapter_run_usage_aggregates_like_a_native_run() -> None:
    acc = ClaudeRunAccumulator()
    acc.begin("go")
    list(
        acc.consume(
            AssistantMessage(
                content=[ToolUseBlock(id="t1", name="Read", input={})],
                model="m",
                usage={"input_tokens": 100, "output_tokens": 10},
            )
        )
    )
    # A tool result is a ModelRequest, not a response — it must not count as a request.
    list(
        acc.consume(
            UserMessage(content=[ToolResultBlock(tool_use_id="t1", content="ok")])
        )
    )
    list(
        acc.consume(
            AssistantMessage(
                content=[TextBlock(text="done")],
                model="m",
                usage={
                    "input_tokens": 120,
                    "output_tokens": 5,
                    "cache_read_input_tokens": 40,
                },
            )
        )
    )

    # AgentRunResult.usage reports the aggregated RunUsage, exactly as a native
    # pydantic-ai run does — summed tokens, one request per model response.
    run_usage = acc.build_result(run_id="run-1", conversation_id="conv-1").usage
    assert run_usage.requests == 2
    assert run_usage.input_tokens == 260
    assert acc.context_used == 160
    last = acc.messages[-1]
    assert isinstance(last, ModelResponse)
    assert last.usage.input_tokens == acc.context_used
    assert run_usage.output_tokens == 15
    assert run_usage.cache_read_tokens == 40


def test_adapter_fills_response_provenance_usage_and_signature() -> None:
    acc = ClaudeRunAccumulator()
    list(
        acc.consume(
            AssistantMessage(
                content=[
                    ThinkingBlock(thinking="hmm", signature="sig-xyz"),
                    TextBlock(text="done"),
                ],
                model="claude-opus-4-8",
                usage={
                    "input_tokens": 120,
                    "output_tokens": 34,
                    "cache_creation_input_tokens": 10,
                    "cache_read_input_tokens": 5,
                    "service_tier": "standard",  # non-int → ignored
                },
                message_id="msg_01ABC",
                stop_reason="end_turn",
                parent_tool_use_id="task_1",
            )
        )
    )

    turn = acc.messages[-1]
    assert isinstance(turn, ModelResponse)

    # Thinking signatures survive with their provider (required for round-trip).
    thinking = turn.parts[0]
    assert isinstance(thinking, ThinkingPart)
    assert thinking.signature == "sig-xyz"
    assert thinking.provider_name == "anthropic"
    assert thinking.provider_details == {"reasoning_format": "summary"}

    # Response provenance is filled from the Claude message.
    assert turn.provider_name == "anthropic"
    assert turn.provider_response_id == "msg_01ABC"
    assert turn.finish_reason == "stop"
    assert turn.provider_details == {
        "finish_reason": "end_turn",
        "parent_tool_use_id": "task_1",
    }

    # Usage maps onto RequestUsage, Anthropic cache names included.
    assert turn.usage.input_tokens == 135
    assert turn.usage.output_tokens == 34
    assert turn.usage.cache_write_tokens == 10
    assert turn.usage.cache_read_tokens == 5
    assert turn.usage.details == {}


def test_normalize_tool_result_content_text_and_image() -> None:
    assert normalize_tool_result_content("hi") == "hi"
    assert normalize_tool_result_content(None) == ""

    png = base64.b64encode(b"PNGDATA").decode()
    items = normalize_tool_result_content(
        [
            {"type": "text", "text": "here is the screenshot"},
            {
                "type": "image",
                "source": {"type": "base64", "media_type": "image/png", "data": png},
            },
            {"type": "weird", "payload": 1},  # unknown block kept verbatim
        ]
    )
    assert isinstance(items, list)
    assert items[0] == "here is the screenshot"
    image = items[1]
    assert isinstance(image, BinaryContent)
    assert image.media_type == "image/png"
    assert image.data == b"PNGDATA"
    assert items[2] == {"type": "weird", "payload": 1}


def test_adapter_tool_result_image_becomes_binary_content() -> None:
    acc = ClaudeRunAccumulator()
    list(
        acc.consume(
            AssistantMessage(
                content=[ToolUseBlock(id="t1", name="Read", input={})], model="m"
            )
        )
    )
    png = base64.b64encode(b"PNGDATA").decode()
    list(
        acc.consume(
            UserMessage(
                content=[
                    ToolResultBlock(
                        tool_use_id="t1",
                        content=[
                            {"type": "text", "text": "screenshot:"},
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": "image/png",
                                    "data": png,
                                },
                            },
                        ],
                    )
                ]
            )
        )
    )

    request = acc.messages[-1]
    assert isinstance(request, ModelRequest)
    ret = request.parts[0]
    assert isinstance(ret, ToolReturnPart)
    # The image is a real file part, not a base64 blob dumped into the result text.
    assert ret.model_response_str() == "screenshot:"
    assert len(ret.files) == 1
    assert isinstance(ret.files[0], BinaryContent)
    assert ret.files[0].data == b"PNGDATA"


def test_adapter_maps_server_tools_to_native_parts() -> None:
    acc = ClaudeRunAccumulator()
    events = list(
        acc.consume(
            AssistantMessage(
                content=[
                    ServerToolUseBlock(
                        id="s1", name="web_search", input={"query": "x"}
                    ),
                    ServerToolResultBlock(tool_use_id="s1", content={"results": []}),
                    TextBlock(text="here you go"),
                ],
                model="claude-opus-4-8",
            )
        )
    )

    # Live stream still renders server tools through the function-tool events the
    # channels already handle (call + result), then the text part.
    assert [type(e) for e in events] == [
        FunctionToolCallEvent,
        FunctionToolResultEvent,
        PartStartEvent,
        PartEndEvent,
    ]

    # Persisted parts are native — a fork reads them as already-executed, both in the
    # same ModelResponse (the result rides the assistant message, not a ModelRequest).
    turn = acc.messages[-1]
    assert isinstance(turn, ModelResponse)
    assert [type(p) for p in turn.parts] == [
        NativeToolCallPart,
        NativeToolReturnPart,
        TextPart,
    ]

    native_call = turn.parts[0]
    assert isinstance(native_call, NativeToolCallPart)
    assert native_call.tool_name == "web_search"
    assert native_call.tool_call_id == "s1"
    assert native_call.provider_name == "anthropic"

    native_return = turn.parts[1]
    assert isinstance(native_return, NativeToolReturnPart)
    assert native_return.tool_name == "web_search"  # recovered from the call by id
    assert native_return.tool_call_id == "s1"
    assert native_return.content == {"results": []}
    assert native_return.provider_name == "anthropic"


def test_map_usage_maps_cache_names_and_preserves_extra_counts() -> None:
    usage = map_usage(
        {
            "input_tokens": 7,
            "output_tokens": 3,
            "cache_creation_input_tokens": 2,
            "cache_read_input_tokens": 1,
            "some_new_count": 9,
            "service_tier": "standard",  # non-int → dropped
        }
    )
    assert usage.input_tokens == 10
    assert usage.output_tokens == 3
    assert usage.cache_write_tokens == 2
    assert usage.cache_read_tokens == 1
    # Unknown integer counts are preserved; already-mapped names don't double up.
    assert usage.details == {"some_new_count": 9}


def test_map_usage_reads_counts_typed_as_floats_and_strings() -> None:
    # Relays fronting the Anthropic wire have been seen typing whole counts as
    # floats or strings; an int-only filter zeroed every one of them.
    usage = map_usage(
        {
            "input_tokens": 2242.0,
            "output_tokens": "150",
            "cache_creation_input_tokens": "0",
            "cache_read_input_tokens": 24576.0,
            "some_new_count": "9.0",
            "service_tier": "standard",  # still not a count
            "cache_creation": {"x": 1},  # nested objects are not counts either
        }
    )
    assert usage.input_tokens == 26818
    assert usage.output_tokens == 150
    assert usage.cache_write_tokens == 0
    assert usage.cache_read_tokens == 24576
    assert usage.details == {"some_new_count": 9}
    # Booleans are ints to Python but never counts.
    assert map_usage({"input_tokens": True}).input_tokens == 0


@pytest.mark.parametrize("value", [True, False, 1.5, "1.5", float("inf"), float("nan")])
def test_map_usage_omits_invalid_counts_but_keeps_valid_ones(
    value: bool | float | str,
) -> None:
    usage = map_usage(
        {"input_tokens": value, "output_tokens": "2", "some_new_count": value}
    )
    assert usage.input_tokens == 0
    assert usage.output_tokens == 2
    assert usage.details == {}


def test_map_usage_warns_when_a_block_carries_no_counts(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="octomate.tentacles.claude.adapter"):
        usage = map_usage({"service_tier": "standard", "server_tool_use": {}})
    assert usage.input_tokens == 0
    assert usage.details == {}
    assert any("carried no counts" in record.message for record in caplog.records)


def test_adapter_accumulates_float_typed_usage_from_the_stream() -> None:
    acc = ClaudeRunAccumulator()
    list(
        acc.consume(
            AssistantMessage(
                content=[TextBlock(text="hello")],
                model="GLM-5.3",
                usage={
                    "input_tokens": 2242.0,
                    "cache_read_input_tokens": 24576.0,
                    "output_tokens": 150.0,
                },
            )
        )
    )

    turn = acc.messages[-1]
    assert isinstance(turn, ModelResponse)
    assert turn.usage.input_tokens == 26818
    assert turn.usage.cache_read_tokens == 24576
    assert turn.usage.output_tokens == 150
    run_usage = acc.build_result(run_id="run-1", conversation_id="conv-1").usage
    assert run_usage.input_tokens == 26818
    assert run_usage.cache_read_tokens == 24576
    assert run_usage.requests == 1


def result_message(usage: JsonObject | None) -> ResultMessage:
    return ResultMessage(
        subtype="success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=False,
        num_turns=1,
        session_id="sess-1",
        result="done",
        usage=usage,
    )


@pytest.mark.parametrize("window", [0, 128000, 1000000])
@pytest.mark.parametrize("matching_model", [False, True])
def test_context_capacity_belongs_to_the_last_response_model(
    window: int, matching_model: bool
) -> None:
    acc = ClaudeRunAccumulator()
    list(acc.consume(AssistantMessage(content=[TextBlock(text="done")], model="m")))
    result = result_message(None)
    result.model_usage = {
        "m" if matching_model else "subagent": {
            "inputTokens": 1,
            "outputTokens": 1,
            "cacheReadInputTokens": 0,
            "cacheCreationInputTokens": 0,
            "webSearchRequests": 0,
            "costUSD": 0.0,
            "contextWindow": window,
            "maxOutputTokens": 8192,
        }
    }
    list(acc.consume(result))
    assert acc.context_window == (window if matching_model and window else 1_000_000)


def test_context_capacity_defaults_without_a_harness_report() -> None:
    acc = ClaudeRunAccumulator()
    assert acc.context_window == 1_000_000
    list(acc.consume(AssistantMessage(content=[TextBlock(text="done")], model="m")))
    list(acc.consume(result_message(None)))
    assert acc.context_window == 1_000_000


def test_adapter_folds_turn_usage_when_no_response_carried_any() -> None:
    acc = ClaudeRunAccumulator()
    acc.begin("go")
    assert acc.context_used is None
    # No usage block at all, then one carrying nothing countable.
    list(acc.consume(AssistantMessage(content=[TextBlock(text="one")], model="m")))
    list(
        acc.consume(
            AssistantMessage(
                content=[TextBlock(text="two")], model="m", usage={"service_tier": "x"}
            )
        )
    )
    list(
        acc.consume(
            result_message(
                {
                    "input_tokens": 300,
                    "cache_read_input_tokens": 4000,
                    "output_tokens": 50,
                }
            )
        )
    )

    # The turn's cumulative count stands in for billing, but cannot describe
    # the last request's context.
    run_usage = acc.build_result(run_id="run-1", conversation_id="conv-1").usage
    assert run_usage.input_tokens == 4300
    assert run_usage.cache_read_tokens == 4000
    assert run_usage.output_tokens == 50
    assert run_usage.requests == 2
    last = acc.messages[-1]
    assert isinstance(last, ModelResponse)
    assert last.usage.input_tokens == 4300
    assert last.usage.cache_read_tokens == 4000
    assert last.usage.output_tokens == 50
    assert acc.context_used is None


def test_adapter_does_not_double_count_turn_usage_over_response_usage() -> None:
    acc = ClaudeRunAccumulator()
    acc.begin("go")
    list(
        acc.consume(
            AssistantMessage(
                content=[TextBlock(text="one")],
                model="m",
                usage={"input_tokens": 100, "output_tokens": 10},
            )
        )
    )
    list(
        acc.consume(
            result_message(
                {"input_tokens": 100, "output_tokens": 10, "cache_read_tokens": 7}
            )
        )
    )

    # Responses carried their own counts, so the cumulative result block is
    # redundant — the run keeps the responses' sum and their own numbers.
    run_usage = acc.build_result(run_id="run-1", conversation_id="conv-1").usage
    assert run_usage.input_tokens == 100
    assert run_usage.output_tokens == 10
    assert run_usage.cache_read_tokens == 0
    last = acc.messages[-1]
    assert isinstance(last, ModelResponse)
    assert last.usage.input_tokens == 100
    assert last.usage.output_tokens == 10


@pytest.mark.parametrize("turn_usage", [False, True])
async def test_adapter_usage_survives_persistence(
    in_memory_engine: AsyncEngine, turn_usage: bool
) -> None:
    manager = ConversationManager()
    thread_id = await a_thread()
    conversation = await manager.ensure(thread_id, agent_tentacle_id="claude")
    acc = ClaudeRunAccumulator()
    acc.begin("go")
    raw: JsonObject = {
        "input_tokens": 300.0,
        "cache_read_input_tokens": "5000",
        "output_tokens": "50",
    }
    list(
        acc.consume(
            AssistantMessage(
                content=[TextBlock(text="done")],
                model="m",
                usage=None if turn_usage else raw,
            )
        )
    )
    if turn_usage:
        list(acc.consume(result_message(raw)))
    await manager.record_agent_run(conversation, str(uuid7()), acc.messages)

    reloaded = await ConversationManager().get(conversation.id)
    last = reloaded.runs[-1].messages[-1]
    assert isinstance(last, ModelResponse)
    assert (
        last.usage.input_tokens,
        last.usage.cache_read_tokens,
        last.usage.output_tokens,
    ) == (5300, 5000, 50)
    usage = await ConversationManager().usage(thread_id)
    assert (
        usage.input_tokens,
        usage.cache_read_tokens,
        usage.output_tokens,
    ) == (5300, 5000, 50)


def stream_event(event: JsonObject) -> StreamEvent:
    return StreamEvent(uuid="u", session_id="s", event=event)


@pytest.mark.parametrize("kind", ["text", "thinking"])
def test_buffered_opening_words_are_rendered_once(
    kind: Literal["text", "thinking"],
) -> None:
    acc = ClaudeRunAccumulator()
    buffered = list(
        acc.consume(
            stream_event(
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": kind},
                }
            )
        )
    )
    buffered += list(
        acc.consume(
            stream_event(
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": f"{kind}_delta", kind: "Good push"},
                }
            )
        )
    )
    rendered = "".join(
        delta.text
        for event in buffered
        if isinstance(event, (PartStartEvent, PartDeltaEvent))
        and (delta := render_stream_event_delta(event)) is not None
    )
    assert rendered == "Good push"


def test_adapter_streams_partial_text_as_token_deltas() -> None:
    acc = ClaudeRunAccumulator()
    acc.begin("say hi")

    events = list(acc.consume(stream_event({"type": "message_start"})))
    events += list(
        acc.consume(
            stream_event(
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                }
            )
        )
    )
    for chunk in ("Hello ", "world"):
        events += list(
            acc.consume(
                stream_event(
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": chunk},
                    }
                )
            )
        )
    events += list(
        acc.consume(stream_event({"type": "content_block_stop", "index": 0}))
    )
    # The completed message persists the block but must NOT re-render it.
    events += list(
        acc.consume(
            AssistantMessage(content=[TextBlock(text="Hello world")], model="m")
        )
    )

    assert [type(event).__name__ for event in events] == [
        "PartStartEvent",
        "PartDeltaEvent",
        "PartDeltaEvent",
        "PartEndEvent",
    ]
    start = events[0]
    assert isinstance(start, PartStartEvent)
    # Buffered start events retain their original content after later deltas arrive.
    assert isinstance(start.part, TextPart)
    assert start.part.content == ""
    first_delta = events[1]
    assert isinstance(first_delta, PartDeltaEvent)
    assert isinstance(first_delta.delta, TextPartDelta)
    assert first_delta.delta.content_delta == "Hello "
    second_delta = events[2]
    assert isinstance(second_delta, PartDeltaEvent)
    assert isinstance(second_delta.delta, TextPartDelta)
    assert second_delta.delta.content_delta == "world"

    # Persisted exactly once, with the full text, off the completed message.
    responses = [m for m in acc.messages if isinstance(m, ModelResponse)]
    assert len(responses) == 1
    [text_part] = responses[0].parts
    assert isinstance(text_part, TextPart)
    assert text_part.content == "Hello world"


def test_adapter_streams_partial_thinking_with_signature() -> None:
    acc = ClaudeRunAccumulator()

    events = list(acc.consume(stream_event({"type": "message_start"})))
    events += list(
        acc.consume(
            stream_event(
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "thinking", "thinking": ""},
                }
            )
        )
    )
    events += list(
        acc.consume(
            stream_event(
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "thinking_delta", "thinking": "weigh it"},
                }
            )
        )
    )
    events += list(
        acc.consume(
            stream_event(
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "signature_delta", "signature": "sig"},
                }
            )
        )
    )
    events += list(
        acc.consume(stream_event({"type": "content_block_stop", "index": 0}))
    )
    events += list(
        acc.consume(
            AssistantMessage(
                content=[ThinkingBlock(thinking="weigh it", signature="sig")],
                model="m",
            )
        )
    )

    kinds = [type(event).__name__ for event in events]
    assert kinds == [
        "PartStartEvent",
        "PartDeltaEvent",
        "PartDeltaEvent",
        "PartEndEvent",
    ]
    content_delta = events[1]
    assert isinstance(content_delta, PartDeltaEvent)
    assert isinstance(content_delta.delta, ThinkingPartDelta)
    assert content_delta.delta.content_delta == "weigh it"
    signature_delta = events[2]
    assert isinstance(signature_delta, PartDeltaEvent)
    assert isinstance(signature_delta.delta, ThinkingPartDelta)
    assert signature_delta.delta.signature_delta == "sig"
    # Persisted once from the completed message, carrying its signature.
    responses = [m for m in acc.messages if isinstance(m, ModelResponse)]
    assert len(responses) == 1
    [thinking_part] = responses[0].parts
    assert isinstance(thinking_part, ThinkingPart)
    assert thinking_part.content == "weigh it"
    assert thinking_part.signature == "sig"
    assert thinking_part.provider_details == {"reasoning_format": "summary"}
    start = events[0]
    assert isinstance(start, PartStartEvent)
    assert isinstance(start.part, ThinkingPart)
    assert start.part.provider_details == {"reasoning_format": "summary"}


@pytest.mark.parametrize("kind", ["text", "thinking"])
@pytest.mark.parametrize("message_start", [False, True])
def test_unstreamed_error_after_partials_is_rendered_and_persisted(
    kind: Literal["text", "thinking"],
    message_start: bool,
) -> None:
    acc = ClaudeRunAccumulator()
    events = []
    frames: list[JsonObject] = [
        {"type": "message_start"},
        {"type": "content_block_start", "index": 0, "content_block": {"type": kind}},
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": f"{kind}_delta", kind: "Checking auth"},
        },
        {"type": "content_block_stop", "index": 0},
    ]
    for raw in frames:
        events.extend(acc.consume(stream_event(raw)))
    completed = AssistantMessage(
        content=[TextBlock(text="Checking auth")]
        if kind == "text"
        else [ThinkingBlock(thinking="Checking auth", signature="")],
        model="m",
    )
    assert list(acc.consume(completed)) == []
    assert len(events) == 3
    if message_start:
        assert list(acc.consume(stream_event({"type": "message_start"}))) == []
    error = AssistantMessage(
        content=[TextBlock(text="Token expired")],
        model="<synthetic>",
        error="authentication_failed",
    )
    failure_events = list(acc.consume(error))
    [previous, response] = acc.messages
    assert isinstance(previous, ModelResponse)
    assert isinstance(response, ModelResponse)
    [part] = response.parts
    assert isinstance(part, TextPart)
    assert part.content == "Token expired"
    assert response.provider_details == {"error": "authentication_failed"}
    assert failure_events == [
        PartStartEvent(index=1, part=part),
        PartEndEvent(index=1, part=part),
    ]


def test_adapter_falls_back_to_block_render_without_partial_stream() -> None:
    # No partial StreamEvents (e.g. a cached turn): the completed message must
    # still render the text as a start/end pair so nothing is silently dropped.
    acc = ClaudeRunAccumulator()
    events = list(
        acc.consume(AssistantMessage(content=[TextBlock(text="instant")], model="m"))
    )
    assert [type(event).__name__ for event in events] == [
        "PartStartEvent",
        "PartEndEvent",
    ]

    empty = map_usage(None)
    assert empty.input_tokens == 0
    assert empty.output_tokens == 0
    assert empty.cache_write_tokens == 0
    assert empty.cache_read_tokens == 0


@pytest.mark.parametrize("end_subtype", ["status", "compact_boundary"])
def test_compaction_status_uses_standard_labels_and_clears_at_end(
    end_subtype: str,
) -> None:
    acc = ClaudeRunAccumulator()
    started = parse_message(
        {"type": "system", "subtype": "status", "status": "compacting"}
    )
    ended = parse_message({"type": "system", "subtype": end_subtype, "status": None})

    assert isinstance(started, SystemMessage)
    assert isinstance(ended, SystemMessage)
    assert list(acc.consume(started)) == [
        RunActivityChangedEvent(activity="compacting", display_text=None)
    ]
    assert list(acc.consume(ended)) == [
        RunActivityChangedEvent(activity="working", display_text=None)
    ]
    assert acc.messages == []


def test_requesting_status_uses_standard_working_label() -> None:
    acc = ClaudeRunAccumulator()
    message = parse_message(
        {"type": "system", "subtype": "status", "status": "requesting"}
    )

    assert isinstance(message, SystemMessage)
    assert list(acc.consume(message)) == [RunActivityChangedEvent(activity="working")]
    assert acc.messages == []


@pytest.mark.parametrize("subtype", ["status", "compact_boundary"])
def test_command_activity_requires_a_model_run(subtype: str) -> None:
    acc = ClaudeRunAccumulator()
    message = parse_message(
        {"type": "system", "subtype": subtype, "status": "compacting"}
    )
    assert isinstance(message, SystemMessage)
    assert list(acc.consume(message, command=True)) == []
    list(
        acc.consume(
            AssistantMessage(content=[TextBlock(text="Checking")], model="claude"),
            command=True,
        )
    )
    assert list(acc.consume(message, command=True)) == [
        RunActivityChangedEvent(
            activity="compacting" if subtype == "status" else "working"
        )
    ]


def test_compaction_boundary_without_start_does_not_announce_compacting() -> None:
    acc = ClaudeRunAccumulator()
    boundary = parse_message({"type": "system", "subtype": "compact_boundary"})

    assert isinstance(boundary, SystemMessage)
    assert list(acc.consume(boundary)) == [RunActivityChangedEvent(activity="working")]


def test_child_task_progress_is_not_a_parent_activity_label() -> None:
    acc = ClaudeRunAccumulator()
    child = parse_message(
        {
            "type": "system",
            "subtype": "task_progress",
            "task_id": "child-1",
            "tool_use_id": "agent-call-1",
            "description": "Searching the codebase",
            "last_tool_name": "Grep",
            "usage": {"total_tokens": 12, "tool_uses": 1, "duration_ms": 20},
            "uuid": str(uuid7()),
            "session_id": "session-1",
        }
    )

    assert isinstance(child, SystemMessage)
    assert list(acc.consume(child)) == []
    assert acc.messages == []


def test_compaction_status_validates_the_sdk_payload() -> None:
    acc = ClaudeRunAccumulator()
    message = parse_message(
        {"type": "system", "subtype": "status", "status": "invented-spinner-verb"}
    )

    assert isinstance(message, SystemMessage)
    with pytest.raises(ValidationError):
        list(acc.consume(message))
