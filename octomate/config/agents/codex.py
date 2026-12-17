"""Codex configuration and SDK option types."""

from __future__ import annotations

import builtins
from typing import ClassVar, Literal

from octomate_protocol.config import HabitatType
from openai_codex import CodexConfig as CodexSdkConfig
from openai_codex.generated.v2_all import ReasoningEffort as CodexReasoningEffort
from pydantic import ConfigDict, Field

from octomate.config.agents.common import AgentConfig, ProtectedPaths
from octomate.config.habitat import BaseHabitatConfig, BubblewrapHabitatConfig
from octomate.types.permissions import CodexPermissionMode

type CodexPersonality = Literal["none", "friendly", "pragmatic"]


type CodexReasoningSummary = Literal[
    "auto",
    "concise",
    "detailed",
    "none",
]


class CodexConfig(AgentConfig):
    """OpenAI Codex SDK runner, selected by `type: codex`.

    Opt-in: the agent is absent unless a `tentacles.<id>` block with `type: codex`
    is supplied. The app-server supplies the model catalog. Most fields below
    are default arguments for Codex SDK calls; the tentacle may compose them with
    per-run overrides before calling the SDK.
    """

    model_config = ConfigDict(extra="ignore")

    habitat_types: ClassVar[tuple[HabitatType, ...]] = (
        HabitatType.native,
        HabitatType.workspace,
        HabitatType.hosted,
    )

    project_habitats: ClassVar[tuple[builtins.type[BaseHabitatConfig], ...]] = (
        BubblewrapHabitatConfig,
    )

    type: Literal["codex"] = "codex"  # ty: ignore[incompatible-mutable-override]
    protected_paths: ProtectedPaths = (".codex/auth.json", ".codex/auth.lock")

    enabled: bool = Field(
        default=True,
        description="Whether to register the Codex tentacle when the config block exists.",
    )
    instrument: bool = Field(
        default=False,
        description="Export native Codex OTLP spans to Octomate's Logfire project "
        "under the driving trace.",
    )
    runtime: CodexSdkConfig = Field(
        default_factory=CodexSdkConfig,
        description=(
            "Default SDK runtime config used to launch the local Codex app-server."
        ),
    )
    permission_mode: CodexPermissionMode = Field(
        default="user_review",
        description=(
            "Codex permission preset: user_review (Ask for approval), auto_review "
            "(Approve for me), or full_access (Full access). The first two restrict "
            "writes to the workspace and review network access; full_access removes "
            "the sandbox and approval prompts."
        ),
    )
    base_instructions: str | None = Field(
        default=None,
        description="Default base instructions for new Codex threads.",
    )
    developer_instructions: str | None = Field(
        default=None,
        description=(
            "Default developer instructions for starting or resuming Codex threads."
        ),
    )
    ephemeral: bool | None = Field(
        default=None,
        description="Default ephemeral flag for newly started Codex threads.",
    )
    personality: CodexPersonality | None = Field(
        default=None,
        description="Default Codex personality preset for threads and turns.",
    )
    effort: CodexReasoningEffort | None = Field(
        default=None,
        description="Default reasoning effort override for Codex turns.",
    )
    summary: CodexReasoningSummary | None = Field(
        default=None,
        description="Default reasoning summary setting for Codex turns.",
    )
    approval_timeout: float | None = Field(
        default=3600.0,
        description=(
            "Seconds to wait for a human Codex approval/answer before the card "
            "expires and the SDK request is denied. An hour by default, because not "
            "answering is the ordinary case rather than the exotic one, and an "
            "unbounded wait leaves the thread unusable for good. None waits "
            "indefinitely."
        ),
    )
