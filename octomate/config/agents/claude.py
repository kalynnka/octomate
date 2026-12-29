"""Claude Code configuration."""

from __future__ import annotations

import json
import os
from importlib.util import find_spec
from pathlib import Path
from typing import Literal

from pydantic import ConfigDict, Field

from octomate.config.agents.common import (
    AgentConfig,
    ConfigPath,
    ProtectedPaths,
    probe_cli,
    public_host_url,
)
from octomate.config.habitat import HabitatMode
from octomate.config.providers import ProviderConfig
from octomate.types.permissions import ClaudePermissionMode
from octomate.types.providers import AgentProbeResult, HostProvider

CLAUDE_CREDENTIALS = ".claude/.credentials.json"


class ClaudeCodeConfig(AgentConfig):
    """Claude Agent SDK runner, selected by `type: claude`.

    Opt-in: the agent is absent unless a block is supplied. The CLI supplies the
    model catalog. `claude` runs as a local subprocess.
    """

    model_config = ConfigDict(extra="ignore")

    type: Literal["claude"] = "claude"  # ty: ignore[incompatible-mutable-override]
    protected_paths: ProtectedPaths = (CLAUDE_CREDENTIALS,)
    executable: ConfigPath | None = Field(
        default=None, description="Path to the Claude Code executable on the host."
    )

    enabled: bool = Field(
        default=True,
        description="Whether to register the Claude tentacle when the config block exists.",
    )
    instrument: bool = Field(
        default=False,
        description="Export native Claude OTLP spans to Octomate's Logfire project "
        "under the driving trace.",
    )
    permission_mode: ClaudePermissionMode | None = Field(
        default=None,
        description="Override Claude Code's default permission mode.",
    )
    max_turns: int | None = None
    approval_timeout: float | None = Field(
        default=3600.0,
        description=(
            "Seconds to wait for a human approval/answer before the card expires "
            "and the pending tool is denied (so the live run unblocks). An hour by "
            "default, because not answering is the ordinary case rather than the "
            "exotic one, and an unbounded wait leaves the thread unusable for good. "
            "None waits indefinitely."
        ),
    )

    def validate_provider(self, provider: ProviderConfig, mode: HabitatMode) -> None:
        if provider.api_format != "anthropic-messages":
            raise ValueError(
                f"Claude provider {provider.name!r} must support Anthropic Messages"
            )
        super().validate_provider(provider, mode)

    @property
    def profile_path(self) -> Path:
        home = os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"
        return super().profile_path or Path(home).expanduser().absolute()

    def probe_host_provider(self) -> AgentProbeResult:
        binary = self.executable
        if binary is None:
            package = find_spec("claude_agent_sdk")
            if package is None or not package.origin:
                return AgentProbeResult("unavailable")
            binary = Path(package.origin).parent / "_bundled/claude"
        home = self.profile_path
        if not home.is_dir():
            return AgentProbeResult("unconfigured")
        status, output = probe_cli(
            binary,
            "auth",
            "status",
            env={"CLAUDE_CONFIG_DIR": str(home)},
        )
        if status != "credentials detected":
            return AgentProbeResult(status)
        provider = HostProvider(self.type, api_format="anthropic-messages")
        try:
            login = json.loads(output)
        except ValueError:
            return AgentProbeResult(status, provider)
        match login:
            case {"authMethod": "oauth_token" | "claude.ai" | "oauth"}:
                provider.auth_type = "oauth"
            case {"authMethod": "api_key" | "apiKey"}:
                provider.auth_type = "api_key"
        if not isinstance(login, dict) or login.get("apiProvider") != "firstParty":
            return AgentProbeResult(status, provider)
        endpoint = os.environ.get("ANTHROPIC_BASE_URL")
        if not endpoint:
            try:
                settings = json.loads((home / "settings.json").read_bytes())
            except OSError, ValueError:
                return AgentProbeResult(status, provider)
            match settings:
                case {"env": {"ANTHROPIC_BASE_URL": str(url)}}:
                    endpoint = url
        provider.base_url = public_host_url(endpoint)
        return AgentProbeResult(status, provider)
