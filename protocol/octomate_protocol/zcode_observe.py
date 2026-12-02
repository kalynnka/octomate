"""Read-only ZCode projections retained as an append-only observation journal.

Display rows are separate from optional native storage snapshots. Native turn
and row identities survive transport reconnects; a revision is not a streaming
sequence number. Extra upstream fields are retained for inspection and replay.
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue
from pydantic.alias_generators import to_camel

from octomate_protocol.zcode_history import CompactionHistory, NativeHistory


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
    native_history: NativeHistory | None = Field(
        default=None,
        description="Optional native snapshot with referenced artifact bytes; distinct from display rows.",
    )
    history_error: str | None = Field(
        default=None,
        description="Why this display snapshot cannot currently be imported.",
    )
    compactions: CompactionHistory | None = Field(
        default=None,
        description="Completed native boundaries, settled only after durable journal upload.",
    )

    @property
    def fork_row(self) -> AssistantText | None:
        """The latest stable assistant boundary in a complete idle display snapshot."""
        if self.kind != "snapshot" or any(
            isinstance(row, TurnHeader) and row.state == "running" for row in self.rows
        ):
            return None
        for row in sorted(self.rows, key=lambda item: item.row_id, reverse=True):
            actions = (row.__pydantic_extra__ or {}).get("actions")
            if (
                isinstance(row, AssistantText)
                and row.entity_id
                and row.state == "complete"
                and isinstance(actions, dict)
                and actions.get("canFork") is True
            ):
                return row
        return None
