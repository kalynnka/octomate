"""Codex model and command metadata and native protocol extensions."""

from pathlib import Path
from typing import Literal, NamedTuple

from openai_codex.generated.v2_all import (
    Model,
    ReasoningEffort,
    SkillScope,
    TurnEnvironmentParams,
)
from openai_codex.generated.v2_all import ThreadForkParams as SdkThreadForkParams
from openai_codex.generated.v2_all import ThreadResumeParams as SdkThreadResumeParams
from openai_codex.generated.v2_all import ThreadStartParams as SdkThreadStartParams
from openai_codex.generated.v2_all import TurnStartParams as SdkTurnStartParams
from pydantic import BaseModel, Field, HttpUrl

from octomate.schemas.commands import CommandDescriptor

type PermissionProfile = Literal[
    "octomate-workspace", ":read-only", ":danger-full-access"
]


class ThreadStartParams(SdkThreadStartParams):
    """Native thread start with the permission-profile field omitted by the SDK."""

    permissions: PermissionProfile = Field(
        description="Native permission profile to select."
    )
    environments: list[TurnEnvironmentParams] | None = Field(
        default=None, description="Execution environments selected for this operation."
    )


class ThreadResumeParams(SdkThreadResumeParams):
    """Native thread resume with the permission-profile field omitted by the SDK."""

    permissions: PermissionProfile = Field(
        description="Native permission profile to select."
    )
    environments: list[TurnEnvironmentParams] | None = Field(
        default=None, description="Execution environments selected for this operation."
    )


class ThreadForkParams(SdkThreadForkParams):
    """Native thread fork with the permission-profile field omitted by the SDK."""

    permissions: PermissionProfile | None = Field(
        default=None,
        description="Native permission profile to select; otherwise inherit.",
    )
    environments: list[TurnEnvironmentParams] | None = Field(
        default=None, description="Execution environments selected for this operation."
    )


class TurnStartParams(SdkTurnStartParams):
    """Native turn start with the permission-profile field omitted by the SDK."""

    permissions: PermissionProfile | None = Field(
        default=None,
        description="Native permission profile; omitted when the habitat supplies external sandboxing.",
    )
    environments: list[TurnEnvironmentParams] | None = Field(
        default=None, description="Execution environments selected for this operation."
    )


class CodexModelCatalog(NamedTuple):
    """Visible native models and their routing namespace and defaults."""

    namespace: str  # Public prefix in "namespace:model" routes. May differ from Codex's provider_id.
    models: list[Model]
    default_model: str | None
    configured_effort: ReasoningEffort | None
    base_url: HttpUrl | None = None


class CodexThreadTitle(BaseModel, extra="forbid", str_strip_whitespace=True):
    """Structured response from the temporary naming thread."""

    title: str = Field(min_length=1, max_length=36)


class ThreadSettingsUpdateResponse(BaseModel):
    """Native acknowledgement that a thread settings update was queued.

    The SDK omits this experimental endpoint. Codex emits
    thread/settings/updated when the settings have been applied for future turns.
    """


class EnvironmentAddResponse(BaseModel):
    """Native acknowledgement of executor registration, omitted by the SDK."""


class CodexCommandDescriptor(CommandDescriptor, frozen=True):
    """An enabled Codex skill, identified by its native invocation path."""

    path: Path = Field(description="The native skill path used for invocation.")
    scope: SkillScope = Field(description="The skill's native discovery scope.")
    plugin_id: str | None = Field(
        default=None, description="The owning Codex plugin ID, when supplied."
    )
