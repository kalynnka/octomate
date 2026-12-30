"""Tentacle declarations keyed by their deployment identity."""

from typing import Annotated

from pydantic import Field

from octomate.config.acp import AcpAgentConfig, AcpChannelConfig
from octomate.config.agents import (
    ClaudeCodeConfig,
    CodexConfig,
    DeepseekConfig,
    InklingConfig,
)
from octomate.config.channels import ChannelConfigVariant
from octomate.config.desktop import DesktopConfig
from octomate.config.github import GithubConfig
from octomate.config.mcp import McpConfigVariant
from octomate.config.trunkline import TrunklineConfig

type TentacleConfigVariant = Annotated[
    AcpAgentConfig
    | AcpChannelConfig
    | ClaudeCodeConfig
    | CodexConfig
    | DeepseekConfig
    | InklingConfig
    | DesktopConfig
    | GithubConfig
    | TrunklineConfig
    | ChannelConfigVariant
    | McpConfigVariant,
    Field(discriminator="type"),
]
