"""The Claude Agent SDK message stream as pydantic-ai parts and events.

`ClaudeRunAccumulator` consumes the live SDK stream and a transcript's typed lines
alike, projecting each into stream events for the channel feelers and persisted
`ModelMessage`s.
"""

from __future__ import annotations

import base64
import logging
from collections.abc import AsyncIterator, Iterator, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal, TypeVar, cast

from anthropic.types import Message as AnthropicMessage
from anthropic.types import TextBlock as AnthropicTextBlock
from anthropic.types import ThinkingBlock as AnthropicThinkingBlock
from anthropic.types import ToolUseBlock as AnthropicToolUseBlock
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
from claude_agent_sdk.types import ContentBlock, Message
from pydantic import TypeAdapter
from pydantic.types import OnErrorOmit
from pydantic_ai import AgentRunResult

# GraphAgentState is private pydantic-ai internals. A Claude run produces no real
# pydantic-ai graph state, so we synthesize the minimal state an AgentRunResult
# needs (message history + run/conversation id); pinned with the SDK version.
from pydantic_ai._agent_graph import GraphAgentState
from pydantic_ai.messages import (
    BinaryContent,
    FinishReason,
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    ModelMessage,
    ModelRequest,
    ModelRequestPart,
    ModelResponse,
    ModelResponsePart,
    NativeToolCallPart,
    NativeToolReturnPart,
    PartDeltaEvent,
    PartEndEvent,
    PartStartEvent,
    TextContent,
    TextPart,
    TextPartDelta,
    ThinkingPart,
    ThinkingPartDelta,
    ToolCallPart,
    ToolReturnPart,
    UserContent,
    UserPromptPart,
)
from pydantic_ai.tools import DeferredToolRequests
from pydantic_ai.usage import RequestUsage, RunUsage

from octomate.events import RunActivityChangedEvent, StreamEvents
from octomate.managers.conversation import ConversationManager
from octomate.schemas.conversation import Conversation
from octomate.tentacles.claude.content import prompt_content
from octomate.tentacles.claude.todos import ClaudeChecklist
from octomate.tentacles.claude.transcript import (
    TranscriptAssistantLine,
    TranscriptUserLine,
    TranscriptUserMessage,
)

StructuredOutputT = TypeVar("StructuredOutputT")

logger = logging.getLogger(__name__)

# The Claude Agent SDK runs against Anthropic; naming the provider lets pydantic-ai
# round-trip the thinking `signature` and keep the provenance fields honest.
CLAUDE_PROVIDER_NAME = "anthropic"

# Claude stop reasons → pydantic-ai's OpenTelemetry-normalized FinishReason, mirroring
# pydantic_ai.models.anthropic._FINISH_REASON_MAP so a forked/replayed Claude run reads
# the same way a native pydantic-ai run does.
FINISH_REASON_MAP: dict[str, FinishReason] = {
    "compaction": "stop",
    "end_turn": "stop",
    "max_tokens": "length",
    "model_context_window_exceeded": "length",
    "stop_sequence": "stop",
    "tool_use": "tool_call",
    "pause_turn": "stop",
    "refusal": "content_filter",
}

usage_counts_adapter: TypeAdapter[dict[str, int]] = TypeAdapter(
    dict[str, OnErrorOmit[int]]
)

status_adapter: TypeAdapter[Literal["compacting", "requesting"] | None] = TypeAdapter(
    Literal["compacting", "requesting"] | None
)


def map_usage[T](raw: dict[str, T] | None) -> RequestUsage:
    """Project a Claude usage block onto pydantic-ai's RequestUsage.

    Anthropic reports uncached input separately; RequestUsage includes cache
    reads and writes in its input total. Whole counts typed as floats or numeric
    strings are read as ints, and other counts are preserved in `details`.
    """
    if not raw:
        return RequestUsage()
    # Pydantic accepts booleans as integers, but they are never token counts.
    counts = usage_counts_adapter.validate_python(
        {key: value for key, value in raw.items() if not isinstance(value, bool)}
    )
    if not counts:
        # A block with nothing countable in it is the wire shape that once zeroed
        # every thread's token stats — say so instead of passing silently.
        logger.warning("usage block carried no counts; raw keys: %s", sorted(raw))
    primary = {
        "input_tokens",
        "output_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
    }
    return RequestUsage(
        input_tokens=counts.get("input_tokens", 0)
        + counts.get("cache_creation_input_tokens", 0)
        + counts.get("cache_read_input_tokens", 0),
        output_tokens=counts.get("output_tokens", 0),
        cache_write_tokens=counts.get("cache_creation_input_tokens", 0),
        cache_read_tokens=counts.get("cache_read_input_tokens", 0),
        details={key: value for key, value in counts.items() if key not in primary},
    )


def normalize_tool_result_content(
    content: str | list[dict[str, Any]] | None,
) -> str | list[str | BinaryContent | dict[str, Any]]:
    """Normalize a Claude tool result into pydantic-ai's tool-return shape.

    A string result stays a string. A block list (Anthropic text/image blocks)
    becomes a list of `str` and `BinaryContent`, so a forked pydantic-ai agent and
    the replay renderer see real files instead of a raw base64 dict dumped into the
    result text. Blocks that aren't plain text or a base64 image are kept verbatim.
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    items: list[str | BinaryContent | dict[str, Any]] = []
    for block in content:
        source = block.get("source")
        if block.get("type") == "text":
            items.append(str(block.get("text", "")))
        elif (
            block.get("type") == "image"
            and isinstance(source, dict)
            and source.get("type") == "base64"
        ):
            items.append(
                BinaryContent(
                    data=base64.b64decode(source.get("data", "")),
                    media_type=str(
                        source.get("media_type", "application/octet-stream")
                    ),
                )
            )
        else:
            items.append(block)
    return items


def assistant_message_from_transcript(message: AnthropicMessage) -> AssistantMessage:
    """The SDK `AssistantMessage` `consume` expects, built from a transcript's typed
    anthropic message — so a session replayed off disk feeds the same translation a
    live SDK run does. Text, thinking, and tool-use blocks carry over; block kinds a
    replay does not need (redacted thinking, server tools) are dropped."""
    content: list[ContentBlock] = []
    for block in message.content:
        if isinstance(block, AnthropicTextBlock):
            content.append(TextBlock(text=block.text))
        elif isinstance(block, AnthropicThinkingBlock):
            content.append(
                ThinkingBlock(thinking=block.thinking, signature=block.signature)
            )
        elif isinstance(block, AnthropicToolUseBlock):
            content.append(
                ToolUseBlock(
                    id=block.id,
                    name=block.name,
                    input=cast("dict[str, Any]", block.input),
                )
            )
    return AssistantMessage(
        content=content,
        model=message.model,
        usage=message.usage.model_dump(),
        stop_reason=message.stop_reason,
        message_id=message.id,
    )


def user_message_from_transcript(message: TranscriptUserMessage) -> UserMessage:
    """The SDK `UserMessage` `consume` expects, built from a transcript's typed user
    message. Only tool-result blocks matter to the run timeline (a plain prompt is
    seeded via `begin`, not consumed), so other content is left out."""
    content = message.content
    if isinstance(content, str):
        return UserMessage(content=content)
    blocks: list[ContentBlock] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "tool_result":
            blocks.append(
                ToolResultBlock(
                    tool_use_id=str(block.get("tool_use_id", "")),
                    content=cast(
                        "str | list[dict[str, Any]] | None", block.get("content")
                    ),
                    is_error=cast("bool | None", block.get("is_error")),
                )
            )
    return UserMessage(content=blocks)


@dataclass
class StreamingBlock:
    """A text/thinking part being streamed live from Claude partial messages.

    `index` is the pydantic-ai part index used across its `PartStart`/`PartDelta`/
    `PartEnd` events; `part` accumulates the delta text so its `.content` matches
    the block Claude finalizes."""

    index: int
    part: TextPart | ThinkingPart


def subagent_name(block: ToolUseBlock | AnthropicToolUseBlock) -> str | None:
    if block.name not in {"Agent", "Task", "Skill"}:
        return None
    name = block.input.get("skill" if block.name == "Skill" else "description")
    if isinstance(name, str):
        return name.strip() or None
    return None


@dataclass
class ClaudeRunAccumulator:
    """Translates a Claude Agent SDK message stream into Octomate's two
    projections of a run, so a routed Claude run renders in the channel exactly
    like a native one:

    - **live stream events** — pydantic-ai `PartStart`/`PartDelta`/`PartEnd` +
      tool call/result events the channel feelers/timeline render as the run
      proceeds (proxying the Claude run to Slack/Lark/web). Ephemeral, never
      persisted.
    - **messages** — the run as pydantic-ai `ModelMessage`s, persisted via
      `record_agent_run`; the reply and its web replay render from these.

    With `include_partial_messages`, Claude streams the raw Anthropic
    `content_block_*` events, so text and thinking render token-by-token via
    `StreamEvent`s; the completed `AssistantMessage` then supplies persistence
    (and renders tool calls, which are not streamed). Tool results arrive in later
    `UserMessage`s and are correlated back to their call by `tool_use_id` to
    recover the tool name pydantic-ai's `ToolReturnPart` requires.
    """

    messages: list[ModelMessage] = field(default_factory=list)
    # Aggregated like a native pydantic-ai run: each response's RequestUsage summed in,
    # one request counted per response. Surfaces via AgentRunResult.usage().
    usage: RunUsage = field(default_factory=RunUsage)
    result_text: str = ""
    session_id: str | None = None
    model_name: str | None = None
    context_window: int = 1_000_000  # Default until the harness reports capacity.
    context_used: int | None = None  # Input tokens of the last measured request.
    # Set when the run was driven with an `output_format` schema: the SDK's
    # validated structured result (a JSON-able object), used by
    # `build_structured_result` instead of the freeform text.
    structured_output: object | None = None
    tool_names: dict[str, str] = field(default_factory=dict)
    checklist: ClaudeChecklist | None = None
    part_index: int = 0
    # In-flight streamed parts for the current message, keyed by Anthropic
    # content-block index.
    streaming_blocks: dict[int, StreamingBlock] = field(default_factory=dict)
    streaming_active: bool = False  # Partials emitted for this message.

    def begin(self, user_prompt: str | Sequence[UserContent] | None) -> None:
        if isinstance(user_prompt, str):
            content = prompt_content(user_prompt)
            user_prompt = [content] if isinstance(content, TextContent) else content
        if user_prompt:
            self.messages.append(
                ModelRequest(parts=[UserPromptPart(content=user_prompt)])
            )

    async def stream(
        self,
        message: Message | TranscriptAssistantLine | TranscriptUserLine,
        *,
        conversation: Conversation | None,
        conversations: ConversationManager,
        command: bool = False,
    ) -> AsyncIterator[StreamEvents[str]]:
        """Load prior tasks only when a call can mutate the conversation's list."""
        for event in self.consume(message, command=command):
            if (
                conversation is not None
                and isinstance(event, FunctionToolCallEvent)
                and event.part.tool_name in {"TaskCreate", "TaskUpdate", "TodoWrite"}
            ):
                if self.checklist is None:
                    self.checklist = await ClaudeChecklist.load(
                        conversations, conversation.id
                    )
                self.checklist.pending[event.part.tool_call_id] = event.part
            yield event

    def consume(
        self,
        message: Message | TranscriptAssistantLine | TranscriptUserLine,
        *,
        command: bool = False,
    ) -> Iterator[StreamEvents[str]]:
        """Translate one message into the run's projections. Accepts both the SDK's
        live message stream and a transcript's typed lines (transcript.py) — a replay
        off disk converts to the SDK shape and shares this one translation."""
        if isinstance(message, TranscriptAssistantLine):
            yield from self._consume_assistant(
                replace(
                    assistant_message_from_transcript(message.message),
                    uuid=message.uuid,
                )
            )
        elif isinstance(message, TranscriptUserLine):
            yield from self._consume_tool_results(
                replace(
                    user_message_from_transcript(message.message),
                    uuid=message.uuid,
                    tool_use_result=message.tool_use_result
                    if isinstance(message.tool_use_result, dict)
                    else None,
                )
            )
        elif isinstance(message, StreamEvent):
            yield from self._consume_stream_event(message)
        elif isinstance(message, AssistantMessage):
            if command and message.model == "<synthetic>":
                self.result_text = "\n".join(
                    block.text
                    for block in message.content
                    if isinstance(block, TextBlock)
                )
                return
            yield from self._consume_assistant(message)
        elif isinstance(message, UserMessage):
            if isinstance(message.content, str) and message.uuid is not None:
                prompts = [
                    item
                    for item in self.messages
                    if isinstance(item, ModelRequest)
                    and any(isinstance(part, UserPromptPart) for part in item.parts)
                ]
                if (
                    len(prompts) == 1
                    and not (prompts[0].metadata or {}).get("native_item_ids")
                    and any(
                        isinstance(part, UserPromptPart)
                        and part.content == message.content
                        for part in prompts[0].parts
                    )
                ):
                    prompts[0].metadata = {"native_item_ids": [message.uuid]}
            yield from self._consume_tool_results(message)
        elif isinstance(message, SystemMessage):
            # A direct command can compact without producing a model run.
            if command and not self.usage.requests:
                return
            if message.subtype == "status":
                status = status_adapter.validate_python(message.data["status"])
                yield RunActivityChangedEvent(
                    activity="compacting" if status == "compacting" else "working"
                )
            elif message.subtype == "compact_boundary":
                yield RunActivityChangedEvent(activity="working")
        elif isinstance(message, ResultMessage):
            if message.session_id:
                self.session_id = message.session_id
            if message.result:
                self.result_text = message.result
            if message.structured_output is not None:
                self.structured_output = message.structured_output
            model_usage = (message.model_usage or {}).get(self.model_name or "")
            if model_usage is not None and model_usage["contextWindow"] > 0:
                self.context_window = model_usage["contextWindow"]
            self.apply_turn_usage(map_usage(message.usage))

    def apply_turn_usage(self, turn: RequestUsage) -> None:
        """Use turn totals only when all assistant responses lack token counts."""
        if not (turn.input_tokens or turn.output_tokens):
            return
        if self.usage.input_tokens or self.usage.output_tokens:
            return
        self.usage.incr(turn)
        for response in reversed(self.messages):
            if isinstance(response, ModelResponse):
                response.usage = turn
                break

    def build_result(self, run_id: str, conversation_id: str) -> AgentRunResult[str]:
        state = GraphAgentState(
            message_history=self.messages,
            usage=self.usage,
            run_id=run_id,
            conversation_id=conversation_id,
        )
        return AgentRunResult(output=self.result_text, _state=state)

    def build_deferred_result(
        self, requests: DeferredToolRequests, *, run_id: str, conversation_id: str
    ) -> AgentRunResult[DeferredToolRequests]:
        """The run as it ended: interrupted for a deferral the graph resumes."""
        state = GraphAgentState(
            message_history=self.messages,
            usage=self.usage,
            run_id=run_id,
            conversation_id=conversation_id,
        )
        return AgentRunResult(output=requests, _state=state)

    def build_structured_result(
        self,
        output_adapter: TypeAdapter[StructuredOutputT],
        run_id: str,
        conversation_id: str,
    ) -> AgentRunResult[StructuredOutputT]:
        # TODO: retry through the Claude agent on validation failure, matching
        # pydantic-ai's structured output repair loop.
        output = output_adapter.validate_python(self.structured_output)
        state = GraphAgentState(
            message_history=self.messages,
            usage=self.usage,
            run_id=run_id,
            conversation_id=conversation_id,
        )
        return AgentRunResult(output=output, _state=state)

    def _take_index(self) -> int:
        index = self.part_index
        self.part_index += 1
        return index

    def _consume_stream_event(
        self, message: StreamEvent
    ) -> Iterator[StreamEvents[str]]:
        """Render Claude's raw Anthropic `content_block_*` stream as live token
        deltas. Text/thinking blocks emit `PartStart`/`PartDelta`/`PartEnd` here;
        the completed `AssistantMessage` then persists them without re-rendering
        (tracked in `streaming_active`). Tool-use blocks are left to the completed
        message, which renders them as function-tool calls."""
        event = message.event
        event_type = event.get("type")
        if event_type == "message_start":
            # A fresh assistant message: its content-block indices restart at 0.
            self.streaming_blocks.clear()
            self.streaming_active = False
            return
        if event_type == "content_block_start":
            index = event.get("index")
            block = event.get("content_block") or {}
            block_type = block.get("type")
            if not isinstance(index, int):
                return
            # Start empty and let the deltas fill the part; the completed message
            # supplies the authoritative content for persistence. Seeding from the
            # start event would double-count the first chunk in the live view.
            if block_type == "text":
                part: TextPart | ThinkingPart = TextPart(content="")
            elif block_type == "thinking":
                part = ThinkingPart(
                    content="",
                    provider_name=CLAUDE_PROVIDER_NAME,
                    provider_details={"reasoning_format": "summary"},
                )
            else:
                return
            self.streaming_active = True
            stream_index = self._take_index()
            self.streaming_blocks[index] = StreamingBlock(index=stream_index, part=part)
            yield PartStartEvent(index=stream_index, part=replace(part))
            return
        if event_type == "content_block_delta":
            index = event.get("index")
            state = self.streaming_blocks.get(index) if isinstance(index, int) else None
            if state is None:
                return
            delta = event.get("delta") or {}
            delta_type = delta.get("type")
            if delta_type == "text_delta" and isinstance(state.part, TextPart):
                text = str(delta.get("text", ""))
                state.part.content += text
                yield PartDeltaEvent(
                    index=state.index,
                    delta=TextPartDelta(text, provider_name=CLAUDE_PROVIDER_NAME),
                )
            elif delta_type == "thinking_delta" and isinstance(
                state.part, ThinkingPart
            ):
                text = str(delta.get("thinking", ""))
                state.part.content += text
                yield PartDeltaEvent(
                    index=state.index,
                    delta=ThinkingPartDelta(
                        content_delta=text, provider_name=CLAUDE_PROVIDER_NAME
                    ),
                )
            elif delta_type == "signature_delta" and isinstance(
                state.part, ThinkingPart
            ):
                yield PartDeltaEvent(
                    index=state.index,
                    delta=ThinkingPartDelta(
                        signature_delta=str(delta.get("signature", "")),
                        provider_name=CLAUDE_PROVIDER_NAME,
                    ),
                )
            return
        if event_type == "content_block_stop":
            index = event.get("index")
            if not isinstance(index, int):
                return
            state = self.streaming_blocks.pop(index, None)
            if state is not None:
                yield PartEndEvent(index=state.index, part=state.part)

    def _consume_assistant(
        self, message: AssistantMessage
    ) -> Iterator[StreamEvents[str]]:
        self.model_name = message.model
        parts: list[ModelResponsePart] = []
        for block in message.content:
            if isinstance(block, TextBlock):
                text = TextPart(content=block.text)
                parts.append(text)
                self.result_text = block.text
                # Partials already streamed the text live; this pass only persists
                # it. Only render here when partials are off (the fallback path).
                if not self.streaming_active:
                    index = self._take_index()
                    yield PartStartEvent(index=index, part=text)
                    yield PartEndEvent(index=index, part=text)
            elif isinstance(block, ThinkingBlock):
                thinking = ThinkingPart(
                    content=block.thinking,
                    signature=block.signature,
                    provider_name=CLAUDE_PROVIDER_NAME,
                    provider_details={"reasoning_format": "summary"},
                )
                parts.append(thinking)
                if not self.streaming_active:
                    index = self._take_index()
                    yield PartStartEvent(index=index, part=thinking)
                    yield PartEndEvent(index=index, part=thinking)
            elif isinstance(block, ToolUseBlock):
                call = ToolCallPart(
                    tool_name=block.name,
                    args=block.input,
                    tool_call_id=block.id,
                )
                parts.append(call)
                self.tool_names[block.id] = block.name
                # A subagent can hand its answer back through this call, not as text.
                report = block.input.get("message")
                if block.name == "SubagentHandback" and isinstance(report, str):
                    self.result_text = report
                yield FunctionToolCallEvent(part=call)
            elif isinstance(block, ServerToolUseBlock):
                # Server-side tools (advisor, web_search, …) are run by the API, so
                # they persist as native parts a forked pydantic-ai agent reads as
                # already-executed rather than as a pending function call. The live
                # event stays the function-tool event the channels already render.
                self.tool_names[block.id] = block.name
                parts.append(
                    NativeToolCallPart(
                        tool_name=block.name,
                        args=block.input,
                        tool_call_id=block.id,
                        provider_name=CLAUDE_PROVIDER_NAME,
                    )
                )
                yield FunctionToolCallEvent(
                    part=ToolCallPart(
                        tool_name=block.name,
                        args=block.input,
                        tool_call_id=block.id,
                    )
                )
            elif isinstance(block, ServerToolResultBlock):
                # A server tool's result rides in the same assistant message as its
                # call, so it belongs to this ModelResponse — not a later ModelRequest.
                name = self.tool_names.get(block.tool_use_id, "")
                parts.append(
                    NativeToolReturnPart(
                        tool_name=name,
                        content=block.content,
                        tool_call_id=block.tool_use_id,
                        provider_name=CLAUDE_PROVIDER_NAME,
                    )
                )
                yield FunctionToolResultEvent(
                    part=ToolReturnPart(
                        tool_name=name,
                        content=block.content,
                        tool_call_id=block.tool_use_id,
                    )
                )
        self.streaming_active = False
        if parts:
            provider_details: dict[str, str] = {}
            if message.stop_reason:
                provider_details["finish_reason"] = message.stop_reason
            if message.parent_tool_use_id:
                provider_details["parent_tool_use_id"] = message.parent_tool_use_id
            if message.error:
                provider_details["error"] = message.error
            response_usage = map_usage(message.usage)
            self.context_used = (
                response_usage.input_tokens if response_usage.has_values() else None
            )
            # Match native pydantic-ai run accounting (see _agent_graph): sum each
            # response's usage into the run usage, one request counted per response.
            self.usage.incr(response_usage)
            self.usage.requests += 1
            self.messages.append(
                ModelResponse(
                    parts=parts,
                    model_name=message.model,
                    usage=response_usage,
                    provider_name=CLAUDE_PROVIDER_NAME,
                    provider_response_id=message.message_id,
                    metadata={"native_item_ids": [message.uuid]}
                    if message.uuid
                    else None,
                    finish_reason=(
                        FINISH_REASON_MAP.get(message.stop_reason)
                        if message.stop_reason
                        else None
                    ),
                    provider_details=provider_details or None,
                )
            )

    def _consume_tool_results(
        self, message: UserMessage
    ) -> Iterator[StreamEvents[str]]:
        if isinstance(message.content, str):
            return
        parts: list[ModelRequestPart] = []
        previous = self.checklist.snapshot if self.checklist else None
        for block in message.content:
            if isinstance(block, ToolResultBlock):
                name = self.tool_names.get(block.tool_use_id, "")
                if block.is_error:
                    part = ToolReturnPart(
                        content=str(block.content) if block.content is not None else "",
                        tool_name=name,
                        tool_call_id=block.tool_use_id,
                        outcome="retried",
                    )
                else:
                    part = ToolReturnPart(
                        tool_name=name,
                        content=normalize_tool_result_content(block.content),
                        tool_call_id=block.tool_use_id,
                    )
                parts.append(part)
                yield FunctionToolResultEvent(part=part)
                if self.checklist is not None:
                    yield from self.checklist.complete(
                        block.tool_use_id,
                        message.tool_use_result,
                        failed=bool(block.is_error),
                    )
        if parts:
            self.messages.append(
                ModelRequest(
                    parts=parts,
                    metadata={"native_item_ids": [message.uuid]}
                    if message.uuid
                    else None,
                )
            )
            if self.checklist is not None and self.checklist.snapshot is not previous:
                self.checklist.record(self.messages[-1])
