"""The Codex app-server notification stream as pydantic-ai parts and events.

`CodexRunAccumulator` folds each notification into stream events for the channel
feelers and persisted `ModelMessage`s, keeping the raw notifications as replay
metadata.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field, replace
from typing import Literal, TypeVar

from openai_codex.generated.v2_all import (
    AgentMessageDeltaNotification,
    AgentMessageThreadItem,
    CommandExecutionOutputDeltaNotification,
    CommandExecutionStatus,
    CommandExecutionThreadItem,
    ContextCompactionThreadItem,
    DynamicToolCallStatus,
    DynamicToolCallThreadItem,
    ErrorNotification,
    ExitedReviewModeThreadItem,
    FileChangeOutputDeltaNotification,
    FileChangePatchUpdatedNotification,
    FileChangeThreadItem,
    ImageUserInput,
    ItemCompletedNotification,
    ItemStartedNotification,
    McpToolCallProgressNotification,
    McpToolCallStatus,
    McpToolCallThreadItem,
    MessagePhase,
    PatchApplyStatus,
    PlanDeltaNotification,
    PlanThreadItem,
    ReasoningSummaryTextDeltaNotification,
    ReasoningTextDeltaNotification,
    ReasoningThreadItem,
    TextUserInput,
    ThreadTokenUsage,
    ThreadTokenUsageUpdatedNotification,
    TurnCompletedNotification,
    TurnPlanStepStatus,
    TurnPlanUpdatedNotification,
    TurnStatus,
    UserMessageThreadItem,
    WebSearchThreadItem,
)
from openai_codex.models import Notification, UnknownNotification
from pydantic import UUID7, BaseModel, TypeAdapter
from pydantic_ai import AgentRunResult

# GraphAgentState is private pydantic-ai internals. A Codex run produces no real
# pydantic-ai graph state, so we synthesize the minimal state an AgentRunResult
# needs (message history + run/conversation id); pinned with the SDK version.
from pydantic_ai._agent_graph import GraphAgentState
from pydantic_ai.messages import (
    BinaryContent,
    FinishReason,
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    ModelMessage,
    ModelResponse,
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
from pydantic_ai.messages import ModelRequest as PydanticModelRequest
from pydantic_ai.tools import DeferredToolRequests
from pydantic_ai.usage import RequestUsage, RunUsage

from octomate.events import RunActivityChangedEvent, StreamEvents
from octomate.schemas.todos import TodoEntry
from octomate.tentacles.checklist import NativeChecklist
from octomate.tentacles.codex.content import answer_part, prompt_content
from octomate.tentacles.codex.html import visualization_text
from octomate.types.json import JsonObject, JsonValue
from octomate.types.todos import TodoStatus

type ToolOutcome = Literal["success", "failed", "denied"]
StructuredOutputT = TypeVar("StructuredOutputT")

CODEX_PROVIDER_NAME = "openai_codex"
CODEX_METADATA_SOURCE = "codex"
PLAN_STATUS: dict[TurnPlanStepStatus, TodoStatus] = {
    TurnPlanStepStatus.pending: "pending",
    TurnPlanStepStatus.in_progress: "in_progress",
    TurnPlanStepStatus.completed: "completed",
}
CODEX_FINISH_REASON_MAP: dict[TurnStatus, FinishReason] = {
    TurnStatus.completed: "stop",
    TurnStatus.interrupted: "stop",
    TurnStatus.failed: "error",
}

json_object_adapter = TypeAdapter[JsonObject](JsonObject)

# Codex thread items that are genuine tool activity, rendered as tool call/return.
# Everything else — agent/user messages, reasoning, plans, and unknown items — is
# content or telemetry, so it is never turned into a fabricated tool.
TOOL_ITEM_TYPES: tuple[type[BaseModel], ...] = (
    CommandExecutionThreadItem,
    FileChangeThreadItem,
    McpToolCallThreadItem,
    DynamicToolCallThreadItem,
    WebSearchThreadItem,
)


@dataclass
class StreamingPartState:
    """A text or thinking part in flight, with the notifications folded into it."""

    index: int
    part: TextPart | ThinkingPart
    events: list[JsonValue] = field(default_factory=list)
    pending_text: str = ""  # Withhold incomplete visualization references from prose.
    raw_text: str = (
        ""  # Accumulated prose before separating a trailing memory citation.
    )
    section_index: int = 0  # Preserve paragraph boundaries between reasoning sections.


@dataclass
class NativeToolState:
    """A Codex tool item in flight.

    Its live and native call parts, and the output and notifications gathered
    before the item completes.
    """

    live_call: ToolCallPart
    native_call: NativeToolCallPart
    output: str = ""
    events: list[JsonValue] = field(default_factory=list)


def map_usage(token_usage: ThreadTokenUsage) -> RequestUsage:
    usage = token_usage.last
    details = {
        "reasoning_output_tokens": usage.reasoning_output_tokens,
        "total_tokens": usage.total_tokens,
    }
    if token_usage.model_context_window is not None:
        details["model_context_window"] = token_usage.model_context_window
    return RequestUsage(
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cache_read_tokens=usage.cached_input_tokens,
        details=details,
    )


def notification_event(notification: Notification) -> JsonObject:
    payload = notification.payload
    if isinstance(payload, UnknownNotification):
        payload_dump = payload.params
    elif isinstance(payload, BaseModel):
        payload_dump = json_object_adapter.validate_python(
            payload.model_dump(
                by_alias=True,
                exclude_none=True,
                mode="json",
                warnings=False,
            )
        )
    else:
        payload_dump = {}
    return {"method": notification.method, "payload": payload_dump}


def codex_metadata(events: list[JsonValue] | None = None) -> JsonObject:
    metadata: JsonObject = {"source": CODEX_METADATA_SOURCE}
    if events:
        metadata["events"] = events
    return metadata


def command_args(item: CommandExecutionThreadItem) -> JsonObject:
    return {
        "command": item.command,
        "cwd": item.cwd.root,
        "status": item.status.value,
        "commandActions": [model_json(action.root) for action in item.command_actions],
    }


def command_outcome(status: CommandExecutionStatus) -> ToolOutcome:
    if status == CommandExecutionStatus.failed:
        return "failed"
    if status == CommandExecutionStatus.declined:
        return "denied"
    return "success"


def patch_outcome(status: PatchApplyStatus) -> ToolOutcome:
    if status == PatchApplyStatus.failed:
        return "failed"
    if status == PatchApplyStatus.declined:
        return "denied"
    return "success"


def mcp_outcome(status: McpToolCallStatus) -> ToolOutcome:
    if status == McpToolCallStatus.failed:
        return "failed"
    return "success"


def dynamic_tool_outcome(status: DynamicToolCallStatus) -> ToolOutcome:
    if status == DynamicToolCallStatus.failed:
        return "failed"
    return "success"


def model_json(value: BaseModel) -> JsonObject:
    return json_object_adapter.validate_python(
        value.model_dump(by_alias=True, exclude_none=True, mode="json", warnings=False)
    )


def thread_item_id(item: BaseModel) -> str:
    """The Codex thread item's own id — every thread item carries a required `id`,
    so tool calls/returns correlate by it. Fail fast rather than fall back to a
    non-unique name, which would conflate two concurrent items of the same type."""
    raw = model_json(item).get("id")
    if not isinstance(raw, str) or not raw:
        raise ValueError(
            f"Codex thread item {type(item).__name__} has no string id to correlate"
        )
    return raw


def tool_name_for_item(item: BaseModel) -> str:
    if isinstance(item, FileChangeThreadItem):
        return "codex_file_change"
    if isinstance(item, McpToolCallThreadItem):
        return "codex_mcp_tool_call"
    if isinstance(item, DynamicToolCallThreadItem):
        return "codex_dynamic_tool_call"
    if isinstance(item, WebSearchThreadItem):
        return "codex_web_search"
    return f"codex_{model_json(item).get('type', type(item).__name__)}"


class CodexRunAccumulator:
    """Translate a Codex SDK notification stream into Octomate run projections."""

    def __init__(self, *, conversation_id: UUID7 | None = None) -> None:
        self.checklist = NativeChecklist(conversation_id) if conversation_id else None
        self.messages: list[ModelMessage] = []
        self.usage = RunUsage()
        self.result_text = ""
        self.thread_id: str | None = None
        self.turn_id: str | None = None
        self.turn_status: TurnStatus | None = None
        self.turn_error: str | None = None
        self.request_usage: RequestUsage | None = None
        self.context_window: int | None = None  # Capacity from the latest token update.
        self.context_used: int | None = None  # Last request's input tokens.
        self.part_index = 0
        self.streaming_parts: dict[str, StreamingPartState] = {}
        self.reasoning_parts: dict[tuple[str, bool], StreamingPartState] = {}
        self.native_tools: dict[str, NativeToolState] = {}
        self.pending_events: list[JsonValue] = []
        self.usage_counted = False

    def begin(self, user_prompt: str | Sequence[UserContent] | None) -> None:
        if isinstance(user_prompt, str):
            content = prompt_content(user_prompt)
            user_prompt = [content] if isinstance(content, TextContent) else content
        if user_prompt:
            self.messages.append(
                PydanticModelRequest(
                    parts=[UserPromptPart(content=user_prompt)],
                    metadata=codex_metadata(),
                )
            )

    def consume(self, notification: Notification) -> Iterator[StreamEvents[str]]:
        event = notification_event(notification)
        payload = notification.payload
        if isinstance(payload, AgentMessageDeltaNotification):
            yield from self.consume_agent_message_delta(payload, event)
        elif isinstance(
            payload,
            ReasoningTextDeltaNotification | ReasoningSummaryTextDeltaNotification,
        ):
            yield from self.consume_reasoning_delta(payload, event)
        elif isinstance(payload, ItemStartedNotification):
            yield from self.consume_item_started(payload, event)
        elif isinstance(payload, CommandExecutionOutputDeltaNotification):
            self.consume_tool_output_delta(payload.item_id, payload.delta, event)
        elif isinstance(payload, FileChangeOutputDeltaNotification):
            self.consume_tool_output_delta(payload.item_id, payload.delta, event)
        elif isinstance(payload, FileChangePatchUpdatedNotification):
            self.consume_file_change_patch_updated(payload, event)
        elif isinstance(payload, McpToolCallProgressNotification):
            self.consume_tool_output_delta(payload.item_id, payload.message, event)
        elif isinstance(payload, PlanDeltaNotification):
            yield from self.consume_plan_delta(payload, event)
        elif isinstance(payload, ItemCompletedNotification):
            yield from self.consume_item_completed(payload, event)
        elif isinstance(payload, ErrorNotification):
            self.consume_error(payload, event)
        elif isinstance(payload, TurnPlanUpdatedNotification):
            self.pending_events.append(event)
            if self.checklist is not None:
                yield from self.checklist.replace(
                    tuple(
                        TodoEntry(content=item.step, status=PLAN_STATUS[item.status])
                        for item in payload.plan
                    )
                )
        elif isinstance(payload, ThreadTokenUsageUpdatedNotification):
            self.thread_id = payload.thread_id
            self.turn_id = payload.turn_id
            self.request_usage = map_usage(payload.token_usage)
            self.context_used = self.request_usage.input_tokens
            self.context_window = payload.token_usage.model_context_window or None
            self.pending_events.append(event)
        elif isinstance(payload, TurnCompletedNotification):
            yield from self.consume_turn_completed(payload, event)
        else:
            self.pending_events.append(event)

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
        *,
        run_id: str,
        conversation_id: str,
    ) -> AgentRunResult[StructuredOutputT]:
        state = GraphAgentState(
            message_history=self.messages,
            usage=self.usage,
            run_id=run_id,
            conversation_id=conversation_id,
        )
        return AgentRunResult(
            output=output_adapter.validate_json(self.result_text),
            _state=state,
        )

    def take_part_index(self) -> int:
        index = self.part_index
        self.part_index += 1
        return index

    def consume_agent_message_delta(
        self, payload: AgentMessageDeltaNotification, event: JsonObject
    ) -> Iterator[StreamEvents[str]]:
        self.thread_id = payload.thread_id
        self.turn_id = payload.turn_id
        state = self.streaming_parts.get(payload.item_id)
        if state is None:
            part = TextPart(
                content="",
                id=payload.item_id,
                provider_name=CODEX_PROVIDER_NAME,
            )
            state = StreamingPartState(index=self.take_part_index(), part=part)
            self.streaming_parts[payload.item_id] = state
            # Buffered consumers must see the part as it was when it started,
            # before later deltas mutate the accumulator's copy.
            yield PartStartEvent(index=state.index, part=replace(part))
        state.events.append(event)
        if isinstance(state.part, TextPart):
            text, state.pending_text = visualization_text(
                state.pending_text + payload.delta
            )
            state.raw_text += text
            visible = answer_part(state.raw_text, partial=True).content
            text = visible[len(state.part.content) :]
            state.part.content += text
            self.result_text += text
            if not text:
                return
            yield PartDeltaEvent(
                index=state.index,
                delta=TextPartDelta(
                    text,
                    provider_name=CODEX_PROVIDER_NAME,
                ),
            )

    def consume_reasoning_delta(
        self,
        payload: ReasoningTextDeltaNotification | ReasoningSummaryTextDeltaNotification,
        event: JsonObject,
    ) -> Iterator[StreamEvents[str]]:
        self.thread_id = payload.thread_id
        self.turn_id = payload.turn_id
        summary = isinstance(payload, ReasoningSummaryTextDeltaNotification)
        key = (payload.item_id, summary)
        state = self.reasoning_parts.get(key)
        if state is None:
            part = ThinkingPart(
                content="",
                id=payload.item_id,
                provider_name=CODEX_PROVIDER_NAME,
                provider_details={
                    "reasoning_format": "summary" if summary else "reasoning"
                },
            )
            state = StreamingPartState(index=self.take_part_index(), part=part)
            self.reasoning_parts[key] = state
            yield PartStartEvent(index=state.index, part=replace(part))
        state.events.append(event)
        if isinstance(state.part, ThinkingPart):
            section_index = payload.summary_index if summary else payload.content_index
            delta = payload.delta
            if section_index != state.section_index and state.part.content:
                delta = "\n\n" + delta
            state.section_index = section_index
            state.part.content += delta
            yield PartDeltaEvent(
                index=state.index,
                delta=ThinkingPartDelta(
                    content_delta=delta,
                    provider_name=CODEX_PROVIDER_NAME,
                ),
            )

    def consume_plan_delta(
        self, payload: PlanDeltaNotification, event: JsonObject
    ) -> Iterator[StreamEvents[str]]:
        self.thread_id = payload.thread_id
        self.turn_id = payload.turn_id
        state = self.streaming_parts.get(payload.item_id)
        if state is None:
            part = TextPart(
                content="",
                id=payload.item_id,
                provider_name=CODEX_PROVIDER_NAME,
            )
            state = StreamingPartState(index=self.take_part_index(), part=part)
            self.streaming_parts[payload.item_id] = state
            yield PartStartEvent(index=state.index, part=replace(part))
        state.events.append(event)
        if isinstance(state.part, TextPart):
            state.part.content += payload.delta
            yield PartDeltaEvent(
                index=state.index,
                delta=TextPartDelta(
                    content_delta=payload.delta,
                    provider_name=CODEX_PROVIDER_NAME,
                ),
            )

    def consume_item_started(
        self, payload: ItemStartedNotification, event: JsonObject
    ) -> Iterator[StreamEvents[str]]:
        self.thread_id = payload.thread_id
        self.turn_id = payload.turn_id
        item = payload.item.root
        if isinstance(item, ContextCompactionThreadItem):
            self.pending_events.append(event)
            yield RunActivityChangedEvent(activity="compacting")
            return
        if isinstance(item, CommandExecutionThreadItem):
            live_call = ToolCallPart(
                tool_name="codex_command_execution",
                args=command_args(item),
                tool_call_id=item.id,
                provider_name=CODEX_PROVIDER_NAME,
            )
            native_call = NativeToolCallPart(
                tool_name=live_call.tool_name,
                args=live_call.args,
                tool_call_id=item.id,
                provider_name=CODEX_PROVIDER_NAME,
            )
            self.native_tools[item.id] = NativeToolState(
                live_call=live_call,
                native_call=native_call,
                events=[event],
            )
            yield FunctionToolCallEvent(part=live_call)
            return
        if isinstance(item, PlanThreadItem):
            part = TextPart(
                content=item.text,
                id=item.id,
                provider_name=CODEX_PROVIDER_NAME,
            )
            self.streaming_parts[item.id] = StreamingPartState(
                index=self.take_part_index(),
                part=part,
                events=[event],
            )
            yield PartStartEvent(
                index=self.streaming_parts[item.id].index, part=replace(part)
            )
            return
        if isinstance(item, TOOL_ITEM_TYPES):
            yield from self.start_native_tool(item, event)
            return
        # Agent/user messages, reasoning, and unknown items are not tools: their text
        # or thinking arrives via the delta/completion handlers, so just keep the raw
        # event for replay metadata rather than fabricating a tool call.
        self.pending_events.append(event)

    def start_native_tool(
        self, item: BaseModel, event: JsonObject
    ) -> Iterator[StreamEvents[str]]:
        args = model_json(item)
        live_call = ToolCallPart(
            tool_name=tool_name_for_item(item),
            args=args,
            tool_call_id=thread_item_id(item),
            provider_name=CODEX_PROVIDER_NAME,
        )
        native_call = NativeToolCallPart(
            tool_name=live_call.tool_name,
            args=live_call.args,
            tool_call_id=live_call.tool_call_id,
            provider_name=CODEX_PROVIDER_NAME,
        )
        self.native_tools[live_call.tool_call_id] = NativeToolState(
            live_call=live_call,
            native_call=native_call,
            events=[event],
        )
        yield FunctionToolCallEvent(part=live_call)

    def consume_tool_output_delta(
        self,
        item_id: str,
        delta: str,
        event: JsonObject,
    ) -> None:
        state = self.native_tools.get(item_id)
        if state is None:
            self.pending_events.append(event)
            return
        state.output += delta
        state.events.append(event)

    def consume_file_change_patch_updated(
        self,
        payload: FileChangePatchUpdatedNotification,
        event: JsonObject,
    ) -> None:
        self.thread_id = payload.thread_id
        self.turn_id = payload.turn_id
        state = self.native_tools.get(payload.item_id)
        if state is None:
            self.pending_events.append(event)
            return
        state.events.append(event)

    def consume_error(self, payload: ErrorNotification, event: JsonObject) -> None:
        self.thread_id = payload.thread_id
        self.turn_id = payload.turn_id
        self.turn_error = payload.error.message
        self.pending_events.append(event)

    def complete_native_tool(
        self, item: BaseModel, event: JsonObject, *, outcome: ToolOutcome
    ) -> Iterator[StreamEvents[str]]:
        args = model_json(item)
        item_id = thread_item_id(item)
        state = self.native_tools.pop(item_id, None)
        if state is None:
            state = NativeToolState(
                live_call=ToolCallPart(
                    tool_name=tool_name_for_item(item),
                    args=args,
                    tool_call_id=item_id,
                    provider_name=CODEX_PROVIDER_NAME,
                ),
                native_call=NativeToolCallPart(
                    tool_name=tool_name_for_item(item),
                    args=args,
                    tool_call_id=item_id,
                    provider_name=CODEX_PROVIDER_NAME,
                ),
            )
            yield FunctionToolCallEvent(part=state.live_call)
        state.events.append(event)
        content = state.output or model_json(item)
        live_return = ToolReturnPart(
            tool_name=state.live_call.tool_name,
            content=content,
            tool_call_id=item_id,
            outcome=outcome,
        )
        native_return = NativeToolReturnPart(
            tool_name=state.live_call.tool_name,
            content=content,
            tool_call_id=item_id,
            provider_name=CODEX_PROVIDER_NAME,
            outcome=outcome,
        )
        yield FunctionToolResultEvent(part=live_return)
        self.messages.append(
            ModelResponse(
                parts=[state.native_call, native_return],
                provider_name=CODEX_PROVIDER_NAME,
                provider_response_id=item_id,
                metadata=codex_metadata(self.take_message_events(state.events)),
            )
        )

    def consume_item_completed(
        self, payload: ItemCompletedNotification, event: JsonObject
    ) -> Iterator[StreamEvents[str]]:
        self.thread_id = payload.thread_id
        self.turn_id = payload.turn_id
        item = payload.item.root
        match item:
            case ContextCompactionThreadItem():
                self.pending_events.append(event)
                yield RunActivityChangedEvent(activity="working")
            case AgentMessageThreadItem() | ExitedReviewModeThreadItem():
                yield from self.complete_agent_message(item, event)
            case ReasoningThreadItem():
                yield from self.complete_reasoning(item, event)
            case CommandExecutionThreadItem():
                yield from self.complete_command(item, event)
            case PlanThreadItem():
                yield from self.complete_plan(item, event)
            case FileChangeThreadItem():
                yield from self.complete_native_tool(
                    item, event, outcome=patch_outcome(item.status)
                )
            case McpToolCallThreadItem():
                yield from self.complete_native_tool(
                    item, event, outcome=mcp_outcome(item.status)
                )
            case DynamicToolCallThreadItem():
                yield from self.complete_native_tool(
                    item, event, outcome=dynamic_tool_outcome(item.status)
                )
            case WebSearchThreadItem():
                yield from self.complete_native_tool(item, event, outcome="success")
            case UserMessageThreadItem():
                self.complete_user_message(item)
                self.pending_events.append(event)
            case _:
                self.pending_events.append(event)

    def complete_user_message(self, item: UserMessageThreadItem) -> None:
        # The first item echoes the prompt already recorded by begin().
        for message in self.messages:
            if not isinstance(message, PydanticModelRequest):
                continue
            metadata = message.metadata or {}
            if not (ids := metadata.get("native_item_ids")):
                message.metadata = {**metadata, "native_item_ids": [item.id]}
                return
            if item.id in ids:
                return

        content: list[UserContent] = []
        for part in item.content:
            match part.root:
                case TextUserInput(text=text):
                    content.append(prompt_content(text))
                case ImageUserInput(url=url):
                    content.append(BinaryContent.from_data_uri(url))
                case _:
                    raise ValueError(
                        f"Unsupported Codex steering input: {part.root.type}"
                    )
        self.messages.append(
            PydanticModelRequest(
                parts=[UserPromptPart(content=content)],
                metadata={**codex_metadata(), "native_item_ids": [item.id]},
            )
        )

    def complete_agent_message(
        self,
        item: AgentMessageThreadItem | ExitedReviewModeThreadItem,
        event: JsonObject,
    ) -> Iterator[StreamEvents[str]]:
        text = (
            item.review if isinstance(item, ExitedReviewModeThreadItem) else item.text
        )
        part = answer_part(visualization_text(text, final=True)[0])
        part.id = item.id
        part.provider_name = CODEX_PROVIDER_NAME
        text = part.content
        state = self.streaming_parts.pop(item.id, None)
        if isinstance(item, AgentMessageThreadItem) and item.questions:
            # The tentacle presents structured questions as a batch. Keep their
            # text and notifications in history without also streaming prose.
            self.messages.append(
                ModelResponse(
                    parts=[part],
                    provider_name=CODEX_PROVIDER_NAME,
                    provider_response_id=item.id,
                    metadata=codex_metadata(
                        self.take_message_events(
                            [*(state.events if state else []), event]
                        )
                    ),
                )
            )
            return
        if state is None or not isinstance(state.part, TextPart):
            state = StreamingPartState(index=self.take_part_index(), part=part)
            yield PartStartEvent(index=state.index, part=part)
        else:
            remaining = text[len(state.part.content) :]
            if remaining:
                yield PartDeltaEvent(
                    index=state.index,
                    delta=TextPartDelta(remaining, provider_name=CODEX_PROVIDER_NAME),
                )
            state.part = part
        state.events.append(event)
        if (
            isinstance(item, ExitedReviewModeThreadItem)
            or item.phase == MessagePhase.final_answer
            or item.phase is None
        ):
            self.result_text = text
        yield PartEndEvent(index=state.index, part=state.part)
        self.messages.append(
            ModelResponse(
                parts=[state.part],
                provider_name=CODEX_PROVIDER_NAME,
                provider_response_id=item.id,
                metadata=codex_metadata(self.take_message_events(state.events)),
            )
        )

    def complete_reasoning(
        self, item: ReasoningThreadItem, event: JsonObject
    ) -> Iterator[StreamEvents[str]]:
        emitted = False
        for summary, texts in ((False, item.content), (True, item.summary)):
            state = self.reasoning_parts.pop((item.id, summary), None)
            streamed = state.part.content if state is not None else ""
            content = "\n\n".join(texts or []) or streamed
            if not content:
                continue
            if state is None:
                part = ThinkingPart(
                    content=content,
                    id=item.id,
                    provider_name=CODEX_PROVIDER_NAME,
                    provider_details={
                        "reasoning_format": "summary" if summary else "reasoning"
                    },
                )
                state = StreamingPartState(index=self.take_part_index(), part=part)
                yield PartStartEvent(index=state.index, part=part)
            else:
                state.part.content = content
            state.events.append(event)
            yield PartEndEvent(index=state.index, part=state.part)
            self.messages.append(
                ModelResponse(
                    parts=[state.part],
                    provider_name=CODEX_PROVIDER_NAME,
                    provider_response_id=item.id,
                    metadata=codex_metadata(self.take_message_events(state.events)),
                )
            )
            emitted = True
        if not emitted:
            self.pending_events.append(event)

    def complete_plan(
        self, item: PlanThreadItem, event: JsonObject
    ) -> Iterator[StreamEvents[str]]:
        state = self.streaming_parts.pop(item.id, None)
        if state is None or not isinstance(state.part, TextPart):
            part = TextPart(
                content=item.text,
                id=item.id,
                provider_name=CODEX_PROVIDER_NAME,
            )
            state = StreamingPartState(index=self.take_part_index(), part=part)
            yield PartStartEvent(index=state.index, part=part)
        else:
            state.part.content = item.text or state.part.content
        state.events.append(event)
        yield PartEndEvent(index=state.index, part=state.part)
        self.messages.append(
            ModelResponse(
                parts=[state.part],
                provider_name=CODEX_PROVIDER_NAME,
                provider_response_id=item.id,
                metadata=codex_metadata(self.take_message_events(state.events)),
            )
        )

    def complete_command(
        self, item: CommandExecutionThreadItem, event: JsonObject
    ) -> Iterator[StreamEvents[str]]:
        state = self.native_tools.pop(item.id, None)
        if state is None:
            live_call = ToolCallPart(
                tool_name="codex_command_execution",
                args=command_args(item),
                tool_call_id=item.id,
                provider_name=CODEX_PROVIDER_NAME,
            )
            state = NativeToolState(
                live_call=live_call,
                native_call=NativeToolCallPart(
                    tool_name=live_call.tool_name,
                    args=live_call.args,
                    tool_call_id=item.id,
                    provider_name=CODEX_PROVIDER_NAME,
                ),
            )
            yield FunctionToolCallEvent(part=live_call)
        state.events.append(event)
        content = (
            item.aggregated_output
            if item.aggregated_output is not None
            else state.output
        )
        live_return = ToolReturnPart(
            tool_name=state.live_call.tool_name,
            content=content,
            tool_call_id=item.id,
            outcome=command_outcome(item.status),
        )
        native_return = NativeToolReturnPart(
            tool_name=state.live_call.tool_name,
            content=content,
            tool_call_id=item.id,
            provider_name=CODEX_PROVIDER_NAME,
            outcome=live_return.outcome,
        )
        yield FunctionToolResultEvent(part=live_return)
        self.messages.append(
            ModelResponse(
                parts=[state.native_call, native_return],
                provider_name=CODEX_PROVIDER_NAME,
                provider_response_id=item.id,
                metadata=codex_metadata(self.take_message_events(state.events)),
            )
        )

    def consume_turn_completed(
        self, payload: TurnCompletedNotification, event: JsonObject
    ) -> Iterator[StreamEvents[str]]:
        self.thread_id = payload.thread_id
        self.turn_id = payload.turn.id
        self.turn_status = payload.turn.status
        if payload.turn.error is not None:
            self.turn_error = payload.turn.error.message
        self.pending_events.append(event)
        if self.request_usage is not None and not self.usage_counted:
            self.usage.incr(self.request_usage)
            self.usage.requests += 1
            for message in reversed(self.messages):
                if isinstance(message, ModelResponse):
                    message.usage = self.request_usage
                    break
            self.usage_counted = True
        for message in reversed(self.messages):
            if isinstance(message, ModelResponse):
                message.finish_reason = CODEX_FINISH_REASON_MAP.get(payload.turn.status)
                provider_details = dict(message.provider_details or {})
                provider_details["turn_status"] = payload.turn.status.value
                if payload.turn.error is not None:
                    provider_details["error"] = payload.turn.error.message
                message.provider_details = provider_details
                break
        else:
            if payload.turn.status == TurnStatus.failed:
                provider_details: JsonObject = {
                    "turn_status": payload.turn.status.value
                }
                if payload.turn.error is not None:
                    provider_details["error"] = payload.turn.error.message
                part = TextPart(
                    content=self.turn_error or "Codex turn failed",
                    provider_name=CODEX_PROVIDER_NAME,
                )
                self.messages.append(
                    ModelResponse(
                        parts=[part],
                        provider_name=CODEX_PROVIDER_NAME,
                        provider_response_id=payload.turn.id,
                        usage=self.request_usage or RequestUsage(),
                        finish_reason="error",
                        provider_details=provider_details,
                        metadata=codex_metadata(self.take_message_events([])),
                    )
                )
                index = self.take_part_index()
                yield PartStartEvent(index=index, part=part)
                yield PartEndEvent(index=index, part=part)

        if self.messages and self.pending_events:
            message = self.messages[-1]
            metadata = dict(message.metadata or {})
            events = metadata.get("events", [])
            if not isinstance(events, list):
                raise ValueError("Codex message events must be a list")
            message.metadata = {
                **metadata,
                **codex_metadata([*events, *self.take_message_events([])]),
            }

        if self.messages and self.checklist is not None:
            self.checklist.record(self.messages[-1])

    def take_message_events(self, events: list[JsonValue]) -> list[JsonValue]:
        message_events = [*self.pending_events, *events]
        self.pending_events = []
        return message_events
