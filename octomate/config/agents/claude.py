"""Claude Code configuration."""

from __future__ import annotations

import os
from importlib.util import find_spec
from pathlib import Path
from typing import ClassVar, Literal

from octomate_protocol.config import HabitatType
from pydantic import ConfigDict, Field

from octomate.config.agents.common import (
    AgentConfig,
    AgentStatus,
    ProtectedPaths,
    probe_cli,
)
from octomate.types.permissions import ClaudePermissionMode

CLAUDE_CREDENTIALS = ".claude/.credentials.json"


class ClaudeCodeConfig(AgentConfig):
    """Claude Agent SDK runner, selected by `type: claude`.

    Opt-in: the agent is absent unless a block is supplied. The CLI supplies the
    model catalog. `claude` runs as a local subprocess.
    """

    model_config = ConfigDict(extra="ignore")

    habitat_types: ClassVar[tuple[HabitatType, ...]] = (
        HabitatType.native,
        HabitatType.workspace,
        HabitatType.hosted,
    )

    type: Literal["claude"] = "claude"  # ty: ignore[incompatible-mutable-override]
    protected_paths: ProtectedPaths = (CLAUDE_CREDENTIALS,)

    enabled: bool = Field(
        default=True,
        description="Whether to register the Claude tentacle when the config block exists.",
    )
    instrument: bool = Field(
        default=False,
        description="Export native Claude OTLP spans to Octomate's Logfire project "
        "under the driving trace.",
    )
    permission_mode: ClaudePermissionMode = Field(
        default="default",
        description=(
            "Approval posture for a Claude conversation whose thread is in no "
            "project, or whose project declares none. Handed to the SDK verbatim."
        ),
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

    def probe_host_provider(self) -> AgentStatus:
        package = find_spec("claude_agent_sdk")
        if package is None or not package.origin:
            return "unavailable"
        home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        if not home.expanduser().is_dir():
            return "unconfigured"
        return probe_cli(
            Path(package.origin).parent / "_bundled/claude", "auth", "status"
        )
