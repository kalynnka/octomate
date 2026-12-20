"""Optional source context and file references carried with cleaned message text."""

from __future__ import annotations

from typing import Literal, Self

from pydantic import BaseModel, Field
from pydantic.json_schema import SkipJsonSchema


class FileReference(BaseModel):
    path: str
    roles: list[str]
    start_line: int | None = None
    end_line: int | None = None
    note: str | None = None


class MessageContext(BaseModel):
    title: str
    text: str
    rollout_ids: list[str] = Field(default_factory=list)


class MessageAgent(BaseModel):
    """The agent session that wrote a prompt in the person's place."""

    id: str = Field(
        description="The session as its harness names it; a subagent's invocation id."
    )
    name: str = Field(description="What the harness calls it; a subagent's type.")


class MessageQuote(BaseModel):
    """One selected passage and the user's optional comment on it."""

    id: str | None = None
    text: str = Field(min_length=1)
    annotation: str | None = None


class MessageAnnotations(BaseModel):
    raw: str = Field(
        description="Original harness text before separating injected context or citations."
    )
    source: Literal["codex", "claude", "deepseek", "channel"]
    quotes: list[MessageQuote] = Field(
        default_factory=list, exclude_if=lambda quotes: not quotes
    )
    agent: MessageAgent | None = Field(
        default=None, description="Who wrote the prompt when no person did."
    )
    contexts: list[MessageContext] = Field(default_factory=list)
    references: list[FileReference] = Field(default_factory=list)

    @classmethod
    def from_channel(cls, channel_id: str, raw: str) -> Self:
        match channel_id:
            case "codex" | "claude" | "deepseek":
                return cls(source=channel_id, raw=raw)
            case _:
                return cls(source="channel", raw=raw)

    def reference(
        self,
        path: str,
        role: str,
        start: int | None = None,
        end: int | None = None,
        note: str | None = None,
    ) -> None:
        for reference in self.references:
            if (reference.path, reference.start_line, reference.end_line) == (
                path,
                start,
                end,
            ):
                if role not in reference.roles:
                    reference.roles.append(role)
                return
        self.references.append(
            FileReference(
                path=path, roles=[role], start_line=start, end_line=end, note=note
            )
        )


InternalMessageAnnotations = SkipJsonSchema[
    MessageAnnotations
]  # Harness context, omitted from tool schemas.
