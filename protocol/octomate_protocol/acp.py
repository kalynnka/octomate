"""Optional run provenance carried by Octomate's ACP bridges."""

from typing import Literal, NotRequired

from pydantic import AwareDatetime, BaseModel, Field
from typing_extensions import TypedDict


class AcpTokenUsage(TypedDict):
    """The ACP turn usage payload shared with bridges that report token totals."""

    inputTokens: int
    outputTokens: int
    totalTokens: int
    cachedReadTokens: NotRequired[int]
    cachedWriteTokens: NotRequired[int]
    thoughtTokens: NotRequired[int]


class AcpRunMetadata(BaseModel):
    """Explicit upstream facts; omitted values are not inferred by the reader."""

    phase: Literal["started", "completed", "failed"]
    timestamp: AwareDatetime | None = None
    turn_id: str | None = None
    trace_id: str | None = None
    model: str | None = None
    effort: str | None = None
    permission_mode: str | None = None
    result_type: str | None = None
    usage: AcpTokenUsage | None = Field(
        default=None,
        description="Reported ACP token counters, validated by the ACP consumer.",
    )
    requests: int | None = Field(default=None, ge=0)


RUN_METADATA_KEY = "octomate.dev/run"


class AcpCommand(BaseModel):
    """Explicit command intent; the bridge validates native identity before dispatch."""

    command_id: str
    arguments: str = ""


COMMAND_METADATA_KEY = "octomate.dev/command"
