"""Translate ACP prompts and run output without owning execution or transport.

Follows Pydantic AI Harness's ACP adapter for text, thinking and function tools,
and adds Octomate's segment output and non-streaming results. Segments use their
existing text representation; reply handles are omitted. Output-tool events are
not rendered: their validated answer arrives through the result events.

Create one translator per session so single-plan clients retain concurrent
checklists across prompts. Tool IDs remain known across deferred resumes.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

import acp
from acp import schema
from pydantic import Json, JsonValue, TypeAdapter, ValidationError

# The default output-tool name has no public re-export in Pydantic AI.
from pydantic_ai._output import DEFAULT_OUTPUT_TOOL_NAME
from pydantic_ai.messages import (
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    NativeToolCallPart,
    NativeToolReturnPart,
    PartDeltaEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
    ThinkingPart,
    ThinkingPartDelta,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_core import to_json
from typing_extensions import TypedDict

from octomate.events import (
    ChecklistKey,
    ResultSegmentEvent,
    ResultTextDeltaEvent,
    RunResultEvent,
    RunStartedEvent,
    TodoSnapshotEvent,
    WireEvent,
)
from octomate.schemas.messages import ModelRequest, ModelResponse
from octomate.schemas.segments import MessageSegment, ReplySegment, TextSegment
from octomate.schemas.thread import ThreadMessage
from octomate.tentacles.checklist import NativeChecklist

# Leave room for the JSON-RPC envelope in clients with a 64 KiB line buffer.
TEXT_CHUNK_BYTES = 48 * 1024
# A JSON preview is escaped again when embedded in its truncation marker.
RAW_PAYLOAD_BYTES = 16 * 1024

type AcpPlanUpdate = (
    schema.AgentPlanUpdate
    | schema.AgentPlanContentUpdate
    | schema.AgentPlanRemovedUpdate
)
type AcpUpdate = (
    schema.AgentMessageChunk
    | schema.AgentThoughtChunk
    | schema.ToolCallStart
    | schema.ToolCallProgress
    | AcpPlanUpdate
)

json_value_adapter = TypeAdapter[JsonValue](JsonValue)
todo_snapshots_adapter = TypeAdapter(list[TodoSnapshotEvent])


class SegmentOutput(TypedDict):
    """Pydantic AI's argument wrapper for the segment-list output tool."""

    response: list[MessageSegment] | Json[list[MessageSegment]]


segment_output_adapter = TypeAdapter(SegmentOutput)


def prompt_segments(request: schema.PromptRequest) -> list[MessageSegment]:
    """Translate the mandatory ACP prompt content into Octomate message segments.

    Text blocks retain their whitespace and order. Resource links use Pydantic AI
    Harness's presentation: the title or name followed by the URI, or the URI alone
    when neither label is present. A link is context, not a local file to open or a
    URL to fetch during translation.

    Image, audio and embedded-resource blocks require optional capabilities this
    adapter does not yet provide. Reject the whole request instead of dropping
    unsupported content. Empty and whitespace-only prompts are rejected before a
    caller records an inbound message or starts a run.
    """
    segments: list[MessageSegment] = []
    for block in request.prompt:
        match block:
            case schema.TextContentBlock(text=text):
                pass
            case schema.ResourceContentBlock():
                label = block.title or block.name
                text = f"{label} ({block.uri})" if label else block.uri
            case _:
                raise acp.RequestError.invalid_params(
                    {"reason": f"Unsupported prompt content: {block.type}"}
                )
        segments.append(TextSegment(data={"text": text}))
    if not any(str(segment).strip() for segment in segments):
        raise acp.RequestError.invalid_params({"reason": "Prompt carried no text"})
    return segments


def tool_payload(part: ToolCallPart | ToolReturnPart) -> JsonValue:
    """Serialize tool data with an explicit oversized-data preview.

    Raw bytes use base64; Pydantic models retain their own serialization settings.
    The limit measures ASCII-escaped JSON, as used by the ACP SDK's transport.
    Unsupported Python values raise a serialization error rather than becoming reprs.
    Only the presentation is bounded; the original event and ledger stay intact.
    """
    match part:
        case ToolCallPart():
            value = part.args
        case ToolReturnPart():
            value = part.content
    payload = json_value_adapter.validate_json(to_json(value, bytes_mode="base64"))
    serialized = json.dumps(payload)
    if len(serialized) <= RAW_PAYLOAD_BYTES:
        return payload
    return {
        "truncated": True,
        "original_length": len(serialized),
        "preview": serialized[:RAW_PAYLOAD_BYTES],
    }


@dataclass
class AcpTranslator:
    """Present a session's run events as typed ACP session-update payloads.

    The caller supplies the session ID when sending each update. Text starts carry
    content too; part ends contain accumulated content and must not be replayed.
    Function-tool execution events, rather than streamed argument fragments, announce
    tools. A repeated call ID after approval is announced only once.
    """

    supports_plans: bool = False
    checklists: dict[ChecklistKey, list[schema.PlanEntry]] = field(default_factory=dict)
    started_tools: set[str] = field(default_factory=set)  # IDs announced this prompt.
    answered: bool = False  # Whether the current model response has emitted an answer.

    def start_prompt(self) -> None:
        self.started_tools.clear()
        self.answered = False

    def replay(
        self, message: ModelRequest | ModelResponse | ThreadMessage
    ) -> list[AcpUpdate | schema.UserMessageChunk]:
        """Render stored public content without model instructions or output-tool plumbing."""
        match message:
            case ThreadMessage() if (
                message.kind != "message" or message.actor_kind == "system"
            ):
                return []
            case ThreadMessage(direction="inbound", raw=raw) if raw:
                self.start_prompt()
                return [
                    schema.UserMessageChunk(
                        session_update="user_message_chunk", content=block
                    )
                    for block in schema.PromptRequest.model_validate_json(raw).prompt
                ]
            case ThreadMessage():
                if message.direction == "inbound":
                    self.start_prompt()
                text = message.message_text or "\n".join(
                    str(segment)
                    for segment in message.segments
                    if not isinstance(segment, ReplySegment)
                )
                return [
                    schema.UserMessageChunk(
                        session_update="user_message_chunk", content=update.content
                    )
                    if message.direction == "inbound"
                    else update
                    for update in self.text_updates(text)
                    if isinstance(update, schema.AgentMessageChunk)
                ]
            case ModelRequest() | ModelResponse():
                parts = message.parts
        updates: list[AcpUpdate | schema.UserMessageChunk] = []
        for part in parts:
            match part:
                case ToolCallPart(tool_name=name) if (
                    name == DEFAULT_OUTPUT_TOOL_NAME
                    and isinstance(message, ModelResponse)
                    and message.state == "interrupted"
                ):
                    updates.extend(self.replay_segment_output(part))
                case ToolCallPart(tool_name=name) | ToolReturnPart(tool_name=name) if (
                    name == DEFAULT_OUTPUT_TOOL_NAME
                ):
                    pass
                case TextPart(content=text):
                    updates.extend(self.text_updates(text))
                case ThinkingPart(content=text):
                    updates.extend(self.text_updates(text, thought=True))
                case ToolCallPart():
                    updates.extend(self.translate(FunctionToolCallEvent(part=part)))
                case NativeToolCallPart():
                    updates.extend(
                        self.translate(
                            FunctionToolCallEvent(
                                part=ToolCallPart(
                                    tool_name=part.tool_name,
                                    args=part.args
                                    if isinstance(part.args, str) or part.args is None
                                    else dict(part.args),
                                    tool_call_id=part.tool_call_id,
                                )
                            )
                        )
                    )
                case ToolReturnPart():
                    updates.extend(self.translate(FunctionToolResultEvent(part=part)))
                    if isinstance(part.metadata, TodoSnapshotEvent) or (
                        isinstance(part.metadata, dict)
                        and part.metadata.get("event_kind") == "todo_snapshot"
                    ):
                        updates.append(
                            self.plan(TodoSnapshotEvent.model_validate(part.metadata))
                        )
                case NativeToolReturnPart():
                    updates.extend(
                        self.translate(
                            FunctionToolResultEvent(
                                part=ToolReturnPart(
                                    tool_name=part.tool_name,
                                    content=part.content,
                                    tool_call_id=part.tool_call_id,
                                    outcome=part.outcome,
                                )
                            )
                        )
                    )
        metadata = message.metadata or {}
        if (snapshot := metadata.get(NativeChecklist.metadata_key)) is not None:
            updates.append(self.plan(TodoSnapshotEvent.model_validate(snapshot)))
        if (snapshots := metadata.get("todo_snapshots")) is not None:
            updates.extend(
                self.plan(snapshot)
                for snapshot in todo_snapshots_adapter.validate_python(snapshots)
            )
        return updates

    def plan(self, snapshot: TodoSnapshotEvent) -> AcpPlanUpdate:
        entries = [
            schema.PlanEntry(
                content=item.content,
                priority="medium",
                status="pending" if item.status == "blocked" else item.status,
            )
            for item in snapshot.items
        ]
        if self.supports_plans:
            plan_id = str(snapshot.conversation_id)
            if snapshot.checklist_id is not None:
                plan_id += f":{snapshot.checklist_id}"
            if not entries:
                return schema.AgentPlanRemovedUpdate(
                    session_update="plan_removed", id=plan_id
                )
            return schema.AgentPlanContentUpdate(
                session_update="plan_update",
                plan=schema.PlanUpdateItems(type="items", id=plan_id, entries=entries),
            )
        if entries:
            self.checklists[snapshot.key] = entries
        else:
            self.checklists.pop(snapshot.key, None)
        return acp.update_plan(
            entry for items in self.checklists.values() for entry in items
        )

    def replay_segment_output(self, part: ToolCallPart) -> list[AcpUpdate]:
        """Recover valid partial segments from an interrupted output-tool response."""
        try:
            match part.args:
                case str() as args:
                    output = segment_output_adapter.validate_json(
                        args, experimental_allow_partial="trailing-strings"
                    )
                case args:
                    output = segment_output_adapter.validate_python(
                        args, experimental_allow_partial="trailing-strings"
                    )
        except ValidationError:
            # Invalid output arguments never became visible message segments.
            return []
        return [
            update
            for segment in output["response"]
            if not isinstance(segment, ReplySegment)
            for update in self.text_updates(str(segment))
        ]

    def translate(self, event: WireEvent) -> list[AcpUpdate]:
        """Return zero or more updates, preserving stream order and tool-call IDs."""
        match event:
            case RunStartedEvent():
                self.answered = False
            case TodoSnapshotEvent():
                return [self.plan(event)]
            case PartStartEvent(part=TextPart(content=text)):
                return self.text_updates(text)
            case PartDeltaEvent(delta=TextPartDelta(content_delta=text)):
                return self.text_updates(text)
            case PartStartEvent(part=ThinkingPart(content=text)):
                return self.text_updates(text, thought=True)
            case PartDeltaEvent(delta=ThinkingPartDelta(content_delta=text)):
                return self.text_updates(text or "", thought=True)
            case ResultTextDeltaEvent(delta=text):
                return self.text_updates(text)
            case ResultSegmentEvent(segment=ReplySegment()):
                return []
            case ResultSegmentEvent(segment=segment):
                return self.text_updates(str(segment))
            case FunctionToolCallEvent(part=part):
                if part.tool_call_id in self.started_tools:
                    return [
                        acp.update_tool_call(
                            tool_call_id=part.tool_call_id, status="in_progress"
                        )
                    ]
                update = acp.start_tool_call(
                    tool_call_id=part.tool_call_id,
                    title=part.tool_name,
                    status="in_progress",
                    raw_input=tool_payload(part),
                )
                self.started_tools.add(part.tool_call_id)
                return [update]
            case FunctionToolResultEvent(part=part):
                # Commentary before a tool is not the next model response's answer.
                self.answered = False
                failed = part.outcome != "success"
                return [
                    acp.update_tool_call(
                        tool_call_id=part.tool_call_id,
                        status="failed" if failed else "completed",
                        raw_output=tool_payload(part),
                    )
                ]
            case RunResultEvent(output=output) if not self.answered:
                if isinstance(output, str):
                    return self.text_updates(output)
                return [
                    update
                    for segment in output or []
                    if not isinstance(segment, ReplySegment)
                    for update in self.text_updates(str(segment))
                ]
        return []

    def text_updates(self, text: str, *, thought: bool = False) -> list[AcpUpdate]:
        """Split text by its JSON-escaped size, without losing Unicode or whitespace."""
        updates: list[AcpUpdate] = []
        chunk: list[str] = []
        size = 0
        for char in text:
            escaped_size = len(json.dumps(char)) - 2
            if chunk and size + escaped_size > TEXT_CHUNK_BYTES:
                updates.append(
                    acp.update_agent_thought_text("".join(chunk))
                    if thought
                    else acp.update_agent_message_text("".join(chunk))
                )
                chunk = []
                size = 0
            chunk.append(char)
            size += escaped_size
        if chunk:
            updates.append(
                acp.update_agent_thought_text("".join(chunk))
                if thought
                else acp.update_agent_message_text("".join(chunk))
            )
        if text and not thought:
            self.answered = True
        return updates
