"""Codex configuration and SDK option types."""

from __future__ import annotations

import os
from enum import StrEnum
from importlib.util import find_spec
from pathlib import Path
from typing import ClassVar, Literal

from octomate_protocol.config import HabitatType
from pydantic import BaseModel, ConfigDict, Field, HttpUrl

from octomate.config.agents.common import (
    AgentConfig,
    AgentStatus,
    ProtectedPaths,
    probe_cli,
)
from octomate.config.providers import (
    ApiFormat,
    ApiKeyAuth,
    OpenAIProviderConfig,
    ProviderConfig,
    ProviderName,
)
from octomate.types.permissions import CodexPermissionMode

type CodexPersonality = Literal["none", "friendly", "pragmatic"]


type CodexReasoningSummary = Literal[
    "auto",
    "concise",
    "detailed",
    "none",
]


class CodexReasoningEffort(StrEnum):
    """Reasoning effort levels accepted by Codex, including forward-compatible names."""

    none = "none"
    minimal = "minimal"
    low = "low"
    medium = "medium"
    high = "high"
    xhigh = "xhigh"
    max = "max"
    ultra = "ultra"

    @classmethod
    def _missing_(cls, value: object) -> CodexReasoningEffort | None:
        if not isinstance(value, str) or not value:
            return None
        member = str.__new__(cls, value)
        member._name_ = value
        member._value_ = value
        return member


class CodexRuntimeConfig(BaseModel):
    """Launch and client-identification settings for the local Codex app-server."""

    model_config = ConfigDict(from_attributes=True)

    codex_bin: str | None = Field(
        default=None,
        description="Explicit path to a local Codex executable.",
    )
    launch_args_override: tuple[str, ...] | None = Field(
        default=None,
        description="Explicit launch arguments replacing the SDK default command.",
    )
    config_overrides: tuple[str, ...] = Field(
        default=(),
        description="Extra Codex `-c` configuration overrides.",
    )
    cwd: str | None = Field(
        default=None,
        description="Working directory for the local Codex app-server.",
    )
    env: dict[str, str] | None = Field(
        default=None,
        description="Environment overrides passed to the local Codex app-server.",
    )
    client_name: str = Field(
        default="codex_python_sdk",
        description="Client identifier sent during Codex initialization.",
    )
    client_title: str = Field(
        default="Codex Python SDK",
        description="Client title sent during Codex initialization.",
    )
    client_version: str | None = Field(
        default=None,
        description=(
            "Client version sent during Codex initialization; defaults to the "
            "installed Codex SDK version when omitted."
        ),
    )
    experimental_api: bool = Field(
        default=True,
        description="Whether to advertise Codex experimental API capabilities.",
    )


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

    type: Literal["codex"] = "codex"  # ty: ignore[incompatible-mutable-override]
    api_formats: ClassVar[tuple[ApiFormat, ...]] = ("openai-responses", "responses")
    provider: ProviderName | None = Field(
        default=None,
        description="Named Responses API provider for Codex running on the host with native or workspace execution. Omit to keep the CLI's own provider.",
    )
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
    runtime: CodexRuntimeConfig = Field(
        default_factory=CodexRuntimeConfig,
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

    def validate_provider(self, provider: ProviderConfig) -> None:
        if self.runtime.launch_args_override is not None:
            raise ValueError(
                "Codex provider requires the standard app-server launch arguments"
            )
        if provider.api_format not in self.api_formats:
            raise ValueError(
                f"Codex provider {self.provider!r} must support OpenAI Responses"
            )
        if not isinstance(provider, OpenAIProviderConfig) or not isinstance(
            provider.auth, ApiKeyAuth
        ):
            raise ValueError(f"Codex provider {self.provider!r} requires an API key")
        if provider.base_url is None:
            return
        url = HttpUrl(provider.base_url)
        if (
            url.username
            or url.password
            or url.query is not None
            or url.fragment is not None
        ):
            raise ValueError(
                "Codex provider URL cannot contain credentials, query parameters or a fragment"
            )

    def probe_host_provider(self) -> AgentStatus:
        if find_spec("openai_codex") is None:
            return "unavailable"
        package = find_spec("codex_cli_bin")
        if package is None or not package.origin:
            return "unavailable"
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        if not home.expanduser().is_dir():
            return "unconfigured"
        return probe_cli(Path(package.origin).parent / "bin/codex", "login", "status")
