"""The config package's public surface: `OctomateConfig` and every leaf model it
validates into, re-exported so a caller imports from `octomate.config` and never has
to know which module owns a name. The deployment itself lives in `base.py`."""

from __future__ import annotations

from octomate.config.acp import AcpAgentConfig, AcpChannelConfig
from octomate.config.agents import (
    AgentConfig,
    AgentRouteModelName,
    ClaudeCodeConfig,
    CodexConfig,
    DeepseekConfig,
    InklingConfig,
)
from octomate.config.artifacts import ArtifactConfig
from octomate.config.auth import AuthConfig
from octomate.config.base import (
    CONFIG_FILES,
    DEFAULTS_DIR,
    OCTOMATE_HOME_ENV,
    OctomateConfig,
    config_files,
    config_home,
)
from octomate.config.channels import (
    AgentModelConfig,
    ChannelConfig,
    ChannelConfigVariant,
    ChannelStreamConfig,
    DiscordChannelConfig,
    DiscordStreamConfig,
    FastapiChannelConfig,
    FastapiStreamConfig,
    LarkChannelConfig,
    LarkStreamConfig,
    NapcatChannelConfig,
    NapcatStreamConfig,
    SlackChannelConfig,
    SlackStreamConfig,
)
from octomate.config.database import DatabaseSettings, database_settings
from octomate.config.desktop import DesktopConfig
from octomate.config.file import FileConfig
from octomate.config.github import GithubConfig
from octomate.config.habitat import (
    NativeHabitatConfig,
    SbxHabitatConfig,
    SrtHabitatConfig,
)
from octomate.config.mcp import (
    BareMcpConfig,
    DiscoveredOAuthMcpConfig,
    McpConfig,
    McpConfigVariant,
    OAuthMcpConfig,
)
from octomate.config.models import (
    AnthropicModelSettings,
    BedrockModelSettings,
    CacheTTL,
    ModelConfig,
    OpenAIModelSettings,
    supported_providers,
)
from octomate.config.oauth import OAuthConfig
from octomate.config.observability import (
    LogfireExporterConfig,
    LoggingConfig,
    LogLevel,
    OtlpExporterConfig,
    TelemetryConfig,
    TelemetryExporterConfig,
    TelemetryInstrumentConfig,
)
from octomate.config.providers import (
    AnthropicProviderConfig,
    ApiKeyAuth,
    BedrockProviderConfig,
    DeepSeekProviderConfig,
    GeminiProviderConfig,
    OpenAIChatGPTOAuthConfig,
    OpenAICodexOAuthConfig,
    OpenAIProviderConfig,
    ProviderAuth,
    ProvidersConfig,
    VertexProviderConfig,
)
from octomate.config.tentacles import TentacleConfigVariant
from octomate.config.trunkline import TrunklineConfig

# Grouped by subsystem behind the section comments below, which say more than
# alphabetical order would; sorting this would strand each comment on the wrong name.
__all__ = [  # noqa: RUF022
    "OctomateConfig",
    "TentacleConfigVariant",
    "AcpAgentConfig",
    "AcpChannelConfig",
    "ArtifactConfig",
    "DesktopConfig",
    "FileConfig",
    "GithubConfig",
    "NativeHabitatConfig",
    "SbxHabitatConfig",
    "SrtHabitatConfig",
    "TrunklineConfig",
    # agents
    "AgentConfig",
    "AgentRouteModelName",
    "ClaudeCodeConfig",
    "CodexConfig",
    "DeepseekConfig",
    "InklingConfig",
    # models
    "AnthropicModelSettings",
    "BedrockModelSettings",
    "CacheTTL",
    "ModelConfig",
    "OpenAIModelSettings",
    "supported_providers",
    # providers
    "AnthropicProviderConfig",
    "ApiKeyAuth",
    "BedrockProviderConfig",
    "DeepSeekProviderConfig",
    "GeminiProviderConfig",
    "OpenAIChatGPTOAuthConfig",
    "OpenAICodexOAuthConfig",
    "OpenAIProviderConfig",
    "ProviderAuth",
    "ProvidersConfig",
    "VertexProviderConfig",
    # database
    "DatabaseSettings",
    "database_settings",
    # config home
    "CONFIG_FILES",
    "DEFAULTS_DIR",
    "OCTOMATE_HOME_ENV",
    "config_files",
    "config_home",
    # mcp
    "DiscoveredOAuthMcpConfig",
    "BareMcpConfig",
    "McpConfig",
    "McpConfigVariant",
    "OAuthMcpConfig",
    # users
    "AuthConfig",
    # channels
    "AgentModelConfig",
    "ChannelConfig",
    "ChannelConfigVariant",
    "ChannelStreamConfig",
    "DiscordChannelConfig",
    "DiscordStreamConfig",
    "FastapiChannelConfig",
    "FastapiStreamConfig",
    "LarkChannelConfig",
    "LarkStreamConfig",
    "NapcatChannelConfig",
    "NapcatStreamConfig",
    "SlackChannelConfig",
    "SlackStreamConfig",
    # oauth
    "OAuthConfig",
    # observability
    "LogfireExporterConfig",
    "LoggingConfig",
    "LogLevel",
    "OtlpExporterConfig",
    "TelemetryConfig",
    "TelemetryExporterConfig",
    "TelemetryInstrumentConfig",
]
