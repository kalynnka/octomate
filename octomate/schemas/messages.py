"""Persisted model messages: pydantic-ai's request and response, blessed to the
polymorphic `model_messages` table."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import field
from typing import TYPE_CHECKING, Annotated, Literal, Self

from arcanus import (
    BaseTransmuter,
    Identity,
    RelationCollection,
    Relationships,
    Transmuter,
)
from arcanus.dataclass import dataclass as arcanus_dataclass
from octomate_protocol.gateway import GatewayTool
from pydantic import (
    UUID7,
    AwareDatetime,
    ConfigDict,
    Field,
    model_validator,
)
from pydantic_ai._utils import now_utc
from pydantic_ai.messages import ModelRequest as PydanticModelRequest
from pydantic_ai.messages import (
    ModelRequestAttempt,
    TextContent,
    TextPart,
    ToolCallPart,
    UserContent,
    UserPromptPart,
    WorkspaceRef,
)
from pydantic_ai.messages import ModelResponse as PydanticModelResponse
from uuid_utils.compat import uuid7

from octomate.models.messages import ModelMessage as ModelMessageModel
from octomate.models.messages import ModelRequest as ModelRequestModel
from octomate.models.messages import ModelResponse as ModelResponseModel
from octomate.schemas.base import sqlalchemy_materia
from octomate.types.json import JsonObject

if TYPE_CHECKING:
    from octomate.schemas.thread import (
        ThreadArtifact,
        ThreadCommand,
        ThreadMessage,
    )

# `metadata` is reserved on SQLAlchemy's DeclarativeBase, so the ORM column
# lives on the `meta` Python attribute. arcanus' bless resolves ORM attributes
# via `field_info.alias or field_name`, so the pydantic field keeps its
# user-facing `metadata` name and aliases to `meta` to bridge the two sides.
dataclass_config = ConfigDict(
    populate_by_name=True,
    validate_by_name=True,
    validate_by_alias=True,
)


def _user_prompt_text(content: str | Sequence[UserContent]) -> str:
    """Plain text of a `UserPromptPart`: the str directly, or the text items of a
    content sequence (skipping multimodal parts and cache points)."""
    if isinstance(content, str):
        return content
    fragments: list[str] = []
    for item in content:
        if isinstance(item, str):
            fragments.append(item)
        elif isinstance(item, TextContent):
            fragments.append(item.content)
    return "\n".join(f for f in fragments if f)


@sqlalchemy_materia.bless(ModelMessageModel)
class ModelMessage(BaseTransmuter, ABC):
    """Polymorphic parent of the message transmuters — just the shared, queryable
    columns. Blessed to the abstract `model_messages` base so arcanus can run one
    polymorphic select that adapts each row to its `ModelRequest`/`ModelResponse`
    subtype (keyed on `kind`). Abstract and never instantiated; the subtypes can't
    subclass it (each already subclasses its pydantic-ai message type), so it is a
    sibling registration that the polymorphic result adapter discovers by `kind`."""

    model_config = ConfigDict(from_attributes=True)

    id: Annotated[UUID7, Identity] = Field(default_factory=uuid7, frozen=True)
    run_id: str | None = None
    compaction_id: UUID7 | None = Field(
        default=None,
        description="Compaction that created or rewrote this message; None for original run messages.",
    )
    conversation_id: str | None = None
    timestamp: AwareDatetime | None = None
    role: Literal["user", "assistant"] = "assistant"
    message_text: str | None = None
    metadata: Annotated[JsonObject | None, Field(alias="meta")] = None

    thread_messages: RelationCollection[
        ThreadMessage | ThreadCommand | ThreadArtifact
    ] = Relationships()

    @abstractmethod
    def _concrete_message(self) -> None:
        """Marks `ModelMessage` abstract: it is a query anchor only. Every row
        materializes as a concrete sibling (`ModelRequest`/`ModelResponse`) via the
        polymorphic adapter, so the base itself is never instantiated."""

    def __lt__(
        self, other: ModelMessage | ModelRequest | ModelResponse | ThreadMessage
    ) -> bool:
        return self.id < other.id

    def __gt__(
        self, other: ModelMessage | ModelRequest | ModelResponse | ThreadMessage
    ) -> bool:
        return self.id > other.id


@sqlalchemy_materia.bless(ModelRequestModel)
@arcanus_dataclass(config=dataclass_config)
class ModelRequest(Transmuter, PydanticModelRequest):
    """A persisted pydantic-ai request; `role` and `message_text` are derived from
    its parts."""

    id: Annotated[UUID7, Identity] = Field(default_factory=uuid7, frozen=True)
    compaction_id: UUID7 | None = Field(
        default=None,
        description="Compaction that created or rewrote this message; None for original run messages.",
    )
    timestamp: AwareDatetime | None = None
    metadata: Annotated[JsonObject | None, Field(alias="meta")] = None
    role: Literal["user", "assistant"] = "assistant"
    message_text: str | None = None
    # The chat rows this request was built from: who said them, and what they
    # said before the prompt dressed it.
    thread_messages: RelationCollection[
        ThreadMessage | ThreadCommand | ThreadArtifact
    ] = Relationships()

    def __lt__(
        self, other: ModelMessage | ModelRequest | ModelResponse | ThreadMessage
    ) -> bool:
        return self.id < other.id

    def __gt__(
        self, other: ModelMessage | ModelRequest | ModelResponse | ThreadMessage
    ) -> bool:
        return self.id > other.id

    @model_validator(mode="after")
    def _derive_message_fields(self) -> Self:
        # A request carrying a user prompt is the user's turn; one carrying only
        # tool returns is assistant-side. Text comes from the user prompt(s).
        self.role = (
            "user"
            if any(isinstance(part, UserPromptPart) for part in self.parts)
            else "assistant"
        )
        if self.message_text is None:
            text = "\n\n".join(
                t
                for part in self.parts
                if isinstance(part, UserPromptPart)
                and (t := _user_prompt_text(part.content))
            )
            self.message_text = text or None
        return self


@sqlalchemy_materia.bless(ModelResponseModel)
@arcanus_dataclass(config=dataclass_config)
class ModelResponse(Transmuter, PydanticModelResponse):
    """A persisted pydantic-ai response; `message_text` is its spoken text,
    including what it delivered through `send`."""

    id: Annotated[UUID7, Identity] = Field(default_factory=uuid7, frozen=True)
    compaction_id: UUID7 | None = Field(
        default=None,
        description="Compaction that created or rewrote this message; None for original run messages.",
    )
    timestamp: AwareDatetime = Field(default_factory=now_utc)
    request_timestamp: AwareDatetime | None = field(
        default=None, compare=False, repr=False
    )
    metadata: Annotated[JsonObject | None, Field(alias="meta")] = None
    workspace_ref: WorkspaceRef | None = Field(
        default=None,
        description="The provider and identifier of the response's workspace, without credentials.",
    )
    history_digest: str | None = Field(
        default=None,
        description="Digest of the response and preceding history used to validate server-side continuation.",
    )
    failed_attempts: list[ModelRequestAttempt] | None = Field(
        default=None,
        description="Earlier model request attempts that failed before this response was produced, in order.",
    )
    role: Literal["user", "assistant"] = "assistant"
    message_text: str | None = None
    # The chat rows that delivered this response's answer.
    thread_messages: RelationCollection[
        ThreadMessage | ThreadCommand | ThreadArtifact
    ] = Relationships()

    def __lt__(
        self, other: ModelMessage | ModelRequest | ModelResponse | ThreadMessage
    ) -> bool:
        return self.id < other.id

    def __gt__(
        self, other: ModelMessage | ModelRequest | ModelResponse | ThreadMessage
    ) -> bool:
        return self.id > other.id

    @model_validator(mode="after")
    def _derive_message_fields(self) -> Self:
        # A response is always assistant-side (the default). Its spoken text is the
        # answer parts plus anything delivered via `send`; thinking and other
        # tool calls are excluded.
        if self.message_text is None:
            fragments: list[str] = []
            for part in self.parts:
                if isinstance(part, TextPart):
                    if part.content:
                        fragments.append(part.content)
                elif isinstance(part, ToolCallPart) and part.tool_name in (
                    GatewayTool.SEND,
                    GatewayTool.SEND.mcp_name,
                ):
                    fragments.append(str(part.args_as_dict()))
            self.message_text = "\n\n".join(fragments) or None
        return self
