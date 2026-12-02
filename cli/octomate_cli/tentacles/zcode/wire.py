"""The subset of ZCode 0.18's app-server contract used by the ACP adapter."""

from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    model_validator,
)
from pydantic.alias_generators import to_camel


class WireModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class RuntimeCapabilities(WireModel):
    session_lifecycle_workspace: Literal[True]


class CliIdentity(BaseModel):
    name: Literal["zcode"]
    version: Literal["0.18.0", "0.18.3"]


class Doctor(BaseModel):
    cli: CliIdentity


class Workspace(WireModel):
    workspace_path: str
    workspace_key: str


class ModelOptions(WireModel):
    reasoning_level: str | None = None


class ModelSelection(WireModel):
    provider_id: str
    model_id: str
    options: ModelOptions | None = None

    @property
    def id(self) -> str:
        return f"{self.provider_id}/{self.model_id}"


class ThoughtLevel(WireModel):
    value: str
    label: str


class ReasoningOptions(WireModel):
    levels: list[ThoughtLevel]
    default_level: str | None = None


class ModelOption(WireModel):
    ref: ModelSelection
    label: str
    description: str | None = None
    disabled_reason: str | None = None
    reasoning: ReasoningOptions | None = None


class ModelSettings(WireModel):
    current: ModelSelection | None = None
    available: list[ModelOption]


class ThoughtSettings(WireModel):
    enabled: bool
    current: str | None = None
    default_level: str | None = None
    available: list[ThoughtLevel]


Mode = Literal["build", "edit", "yolo", "guarded", "auto"]


class ModeSettings(WireModel):
    current: Mode


class ExecutionState(WireModel):
    mode: Mode
    plan_enabled: bool


class SubscriptionAck(WireModel):
    subscription_id: str


class Subscription(WireModel):
    ack: SubscriptionAck


class Settings(WireModel):
    model: ModelSettings
    thought_level: ThoughtSettings
    mode: ModeSettings
    plan_enabled: bool | None = None


class SessionInfo(WireModel):
    session_id: str
    workspace: Workspace


class Snapshot(WireModel):
    session: SessionInfo
    settings: Settings


class PermissionOption(WireModel):
    option_id: str
    kind: str
    name: str
    response: dict[str, JsonValue]


class PermissionRequest(WireModel):
    session_id: str
    tool_call_id: str
    tool_name: str
    reason: str
    input: JsonValue
    options: list[PermissionOption]


class QuestionOption(WireModel):
    value: str
    label: str


class Question(WireModel):
    question: str
    header: str
    options: list[QuestionOption]
    multi_select: bool = False


class UserInputRequest(WireModel):
    session_id: str
    prompt: str | None = None
    questions: list[Question] = Field(default_factory=list)
    form_schema: dict[str, JsonValue] | None = Field(default=None, alias="schema")


class Streaming(WireModel):
    kind: Literal[
        "start",
        "finish",
        "error",
        "text_start",
        "text_delta",
        "text_end",
        "reasoning_start",
        "reasoning_delta",
        "reasoning_end",
        "tool_input_start",
        "tool_input_delta",
        "tool_input_end",
        "tool_call",
    ]
    delta: str | None = None
    assistant_message_id: str | None = None
    part_id: str | None = None
    tool_call_id: str | None = None
    tool_name: str | None = None
    input: JsonValue = None


class ModelUsage(WireModel):
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    total_tokens: int = Field(ge=0)
    cache_read_tokens: int | None = Field(default=None, ge=0)
    cache_write_tokens: int | None = Field(default=None, ge=0)
    reasoning_tokens: int | None = Field(default=None, ge=0)
    model_request_count: int | None = Field(default=None, ge=0)


class Completed(WireModel):
    response: str
    result_type: Literal[
        "success",
        "cancelled",
        "error_max_turns",
        "error_max_budget",
        "error_during_execution",
        "error_max_tool_calls",
    ]
    usage: ModelUsage | None = None


class ErrorDetail(WireModel):
    message: str


class Failed(WireModel):
    error: ErrorDetail


class Tool(WireModel):
    kind: Literal["scheduled", "started", "progress", "result", "error", "batch", "raw"]
    tool_call_id: str | None = None
    tool_name: str | None = None
    input: JsonValue = None
    result: JsonValue = None
    error: ErrorDetail | None = None
    stdout_tail: str | None = None
    stderr_tail: str | None = None

    @model_validator(mode="after")
    def validate_tool_event(self) -> Self:
        if self.kind != "batch" and not self.tool_call_id:
            raise ValueError("Tool events require a tool call ID")
        if self.kind == "result" and self.result is None:
            raise ValueError("Tool results require a result payload")
        if self.kind == "error" and self.error is None:
            raise ValueError("Tool errors require an error payload")
        return self


class Event(WireModel):
    session_id: str
    seq: int = Field(ge=0)
    timestamp: int | None = Field(default=None, ge=0, le=253402300799999)
    turn_id: str | None = None
    trace_id: str | None = None


class StartedPayload(WireModel):
    message_id: str | None = None


class StartedEvent(Event):
    type: Literal["turn.started"]
    payload: StartedPayload = Field(default_factory=StartedPayload)


class StreamingEvent(Event):
    type: Literal["model.streaming"]
    payload: Streaming


class ToolEvent(Event):
    type: Literal["tool.updated"]
    payload: Tool


class CompletedEvent(Event):
    type: Literal["turn.completed"]
    payload: Completed


class FailedEvent(Event):
    type: Literal["turn.failed"]
    payload: Failed


run_event_adapter = TypeAdapter(
    Annotated[
        StartedEvent | StreamingEvent | ToolEvent | CompletedEvent | FailedEvent,
        Field(discriminator="type"),
    ]
)
json_adapter = TypeAdapter(JsonValue)
object_adapter = TypeAdapter(dict[str, JsonValue])


class AccountAccess(WireModel):
    type: Literal["zhipu-account"]
    account_type: Literal["bigmodel", "zai"]
    mode: Literal["individual-coding-plan"]
    entitled: Literal[True]


class AuthRequest(WireModel):
    session_id: str
    workspace: Workspace
    provider_id: str
    account_access: AccountAccess
    expected_account_scope: str | None = None
    rejected_project_token_fingerprint: str | None = None


class ForkActions(WireModel):
    can_fork: bool = False


class ForkRow(WireModel):
    row_id: int
    entity_id: str | None = None
    kind: str
    actions: ForkActions | None = None


class ForkRows(WireModel):
    window: list[ForkRow]


class ForkSnapshot(WireModel):
    revision: int
    log_epoch: str
    rows: ForkRows


class NativeForkReply(WireModel):
    type: Literal["forkAssistant"]
    session_id: str


class AcceptedFork(WireModel):
    status: Literal["accepted"]
    result: NativeForkReply
