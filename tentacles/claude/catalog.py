"""Model, permission and command metadata in Claude Code's initialize response."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import get_args

from claude_agent_sdk.types import EffortLevel as ClaudeEffort
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, TypeAdapter
from pydantic.alias_generators import to_camel

from octomate.schemas.commands import CommandDescriptor
from octomate.types.model import ModelCatalog
from octomate.types.permissions import ClaudePermissionMode

claude_effort_adapter = TypeAdapter(ClaudeEffort)
claude_permission_adapter = TypeAdapter(ClaudePermissionMode)
CLAUDE_PERMISSION_MODES: tuple[ClaudePermissionMode, ...] = get_args(
    ClaudePermissionMode
)

# Only annotate commands actually returned by initialize; SDK and terminal
# command surfaces differ. Session-local settings would be reset on the next run.
HOST_COMMANDS: dict[str, str] = {
    "model": "Use Octomate's agent/model picker when starting a conversation.",
    "effort": "Use /effort to save the conversation's reasoning effort.",
    "permissions": "Use Octomate's permission control to save the conversation's mode.",
    "resume": "Select the conversation in Octomate instead of changing its native session.",
}


class ClaudeCommandDescriptor(CommandDescriptor, frozen=True):
    """A native initialize command normalized for the shared catalog."""

    id: str = Field(
        min_length=1,
        validation_alias=AliasChoices("id", "name"),
        description="Claude's canonical command name, used for invocation.",
    )
    argument_hint: str | None = Field(
        default=None,
        validation_alias=AliasChoices("argument_hint", "argumentHint"),
        description="The runtime's argument hint, including an empty hint.",
    )
    aliases: tuple[str, ...] = Field(
        default=(), description="Additional command names advertised by Claude."
    )


CONTROL_COMMANDS: dict[str, ClaudeCommandDescriptor] = {
    command.id: command
    for command in (
        ClaudeCommandDescriptor(
            id="plan",
            name="plan",
            description="Enter plan mode, or return to default permissions.",
            argument_hint="[on|off]",
            accepts_attachments=False,
        ),
        ClaudeCommandDescriptor(
            id="fork",
            name="fork",
            description="Copy this conversation into an independent thread.",
            accepts_attachments=False,
        ),
    )
}


@dataclass(frozen=True, slots=True, kw_only=True)
class ClaudeModelCatalog(ModelCatalog):
    aliases: Mapping[str, str]

    def resolve(self, name: str) -> str | None:
        """Claude transcripts omit context windows. Prefer the larger window for replay."""
        if name in self.models:
            return name
        bare = name.rpartition(":")[2]
        alias = self.aliases.get(bare) or self.aliases.get(bare.partition("[")[0])
        if alias is not None:
            return alias
        windows = [
            key
            for key in self.models
            if key.partition(":")[2].partition("[")[0] == bare
        ]
        return max(windows, key=lambda key: "[" in key, default=None)


class ClaudeModelInfo(BaseModel):
    """One model in Claude Code's catalog, as its initialize response lists it."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    value: str
    # The model `value` runs; Claude Code's own names, such as `opus`, move to
    # newer models as it updates.
    resolved_model: str | None = None
    display_name: str
    description: str | None = None
    supports_effort: bool | None = None
    supported_effort_levels: list[ClaudeEffort] | None = None


class ClaudeAccountInfo(BaseModel):
    """The account block of Claude Code's initialize response."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    api_provider: str | None = None


class ClaudeServerInfo(BaseModel):
    """Claude Code's initialize response, cached by the SDK during connection."""

    models: list[ClaudeModelInfo] = Field(min_length=1)
    current_permission_mode: ClaudePermissionMode | None = None
    account: ClaudeAccountInfo = Field(default_factory=ClaudeAccountInfo)
    commands: list[ClaudeCommandDescriptor] | None = Field(
        default=None,
        description="Native command metadata; omitted means discovery is unsupported, "
        "while an empty list is a successful empty catalog.",
    )
