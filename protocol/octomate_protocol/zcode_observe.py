"""Read-only ZCode projections retained as an append-only observation journal.

These are display rows, not the runtime's effective model context. Native turn
and row identities survive transport reconnects; a revision is not a streaming
sequence number. Extra upstream fields are retained for inspection and replay.
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue
from pydantic.alias_generators import to_camel


class Row(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="allow"
    )

    __pydantic_extra__: dict[str, JsonValue] = Field(init=False)
    row_id: int = Field(ge=0)
    turn_id: str = Field(min_length=1)
    created_at: float
    entity_id: str | None = None
    product_turn_id: str | None = None


class TurnHeader(Row):
    kind: Literal["turnHeader"]
    state: Literal["running", "completedSuccess", "completedInterrupted", "failed"]
    started_at: float
    ended_at: float | None = None
    output_tokens: int | None = None


class UserInput(Row):
    kind: Literal["userInput"]
    text: str
    origin: str


class AssistantText(Row):
    kind: Literal["assistantText"]
    text: str
    state: Literal["streaming", "complete", "interrupted", "failed"]
    model: str | None = None


class Reasoning(Row):
    kind: Literal["reasoning"]
    text: str
    state: Literal["streaming", "complete", "interrupted"]


class ToolCall(Row):
    kind: Literal["toolCall"]
    tool_call_id: str
    tool_name: str
    status: Literal[
        "inputStreaming", "pendingApproval", "running", "success", "error", "cancelled"
    ]
    input_text: str
    input: JsonValue = None
    output: JsonValue = None
    error: dict[str, JsonValue] | None = None


class DisplayRow(Row):
    kind: Literal[
        "artifact", "subagent", "hookInvocation", "timelineMarker", "unreadable"
    ]


type ConversationRow = Annotated[
    TurnHeader | UserInput | AssistantText | Reasoning | ToolCall | DisplayRow,
    Field(discriminator="kind"),
]


class Observation(BaseModel):
    """One source update; only a complete snapshot permits terminal settlement.

    A snapshot contains all pages, in ascending row order, from one epoch and
    revision. Updates may repeat a revision while text grows. A source failure
    is reported explicitly and never interpreted as a completed native turn.
    """

    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    source: Literal["desktop", "app-server"]
    session_id: str = Field(min_length=1)
    cwd: str
    title: str = ""
    kind: Literal["snapshot", "rows", "status", "unavailable"]
    log_epoch: str = ""
    revision: int = Field(default=0, ge=0)
    rows: list[ConversationRow] = Field(default_factory=list)
    phase: str | None = None
    detail: str | None = None
    delayed: bool = False
    historical: bool = False
