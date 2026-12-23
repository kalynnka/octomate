"""The deployment: what a config home is, and the settings class it validates into.

A deployment is a *config home* — one directory holding one flat file per subsystem,
with all tentacle declarations in `tentacles.yaml`. Each file's
top-level keys are `OctomateConfig` field names, which is what lets several files
add up to one settings payload with no wrapper key and no section to traverse.

The home is chosen, never merged. `$OCTOMATE_HOME` wins outright and is obeyed even
when empty — that is what makes the test suite's isolation total. Absent it, the
project's own `./.octomate/config/` is preferred over the machine's
`~/.octomate/config/`, but only if it actually holds config. The `config/`
subdirectory is what marks the server's files as such: `.octomate/` itself belongs
to the database and the client's `cli.toml`, which are not deployment config and
must not make a directory look like one.

The packaged defaults under `defaults/` are the floor beneath whichever home wins.
They are layered per top-level key and wholesale — a home that declares `tentacles:`
replaces the default `tentacles:` entirely rather than merging into it, which is the
behaviour `octomate.default.yaml` and `octomate.yaml` had between them.
"""

from __future__ import annotations

from ipaddress import IPv4Address
from pathlib import Path
from typing import Annotated, Self

from octomate_protocol.config import CONFIG_FILES, config_home
from octomate_protocol.config import OCTOMATE_HOME_ENV as OCTOMATE_HOME_ENV
from pydantic import (
    BaseModel,
    ByteSize,
    ConfigDict,
    Field,
    IPvAnyAddress,
    PositiveInt,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_core import InitErrorDetails, PydanticCustomError
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)

from octomate.config.acp import AcpAgentConfig, AcpChannelConfig
from octomate.config.agents import AgentConfig, CodexConfig, InklingConfig
from octomate.config.artifacts import ArtifactConfig
from octomate.config.auth import AuthConfig
from octomate.config.channels import (
    ChannelConfig,
    DiscordChannelConfig,
    LarkChannelConfig,
    SlackChannelConfig,
)
from octomate.config.file import FileConfig
from octomate.config.habitat import HabitatConfig, HabitatName, NativeHabitatConfig
from octomate.config.mcp import (
    DiscoveredOAuthMcpConfig,
    OAuthMcpConfig,
)
from octomate.config.mcp.base import AuthorizationCodeFlowConfig
from octomate.config.models import supported_providers
from octomate.config.oauth import OAuthConfig
from octomate.config.observability import LogfireConfig, LoggingConfig
from octomate.config.providers import ProvidersConfig
from octomate.config.tentacles import TentacleConfigVariant

DEFAULTS_DIR = Path(__file__).parent / "defaults"


def config_files() -> tuple[Path, ...]:
    """Every YAML a settings class should read, weakest first.

    Absent files are passed through rather than filtered: pydantic-settings skips a
    path that is not a file, and listing them all keeps the returned tuple a
    description of the search rather than of this machine.
    """
    home = config_home()
    return tuple(DEFAULTS_DIR / name for name in CONFIG_FILES) + tuple(
        home / name for name in CONFIG_FILES
    )


class AttachmentConfig(BaseModel):
    """File transfer limits for this deployment."""

    model_config = ConfigDict(extra="forbid")

    max_http_body_size: ByteSize = Field(
        default=ByteSize(210_000_000),
        gt=0,
        description="Maximum upload request size including multipart framing, in bytes.",
    )
    max_file_size: ByteSize = Field(
        default=ByteSize(100_000_000),
        gt=0,
        description="Maximum size in bytes of an incoming attachment or supplied thumbnail. Transcripts and generated files are excluded.",
    )
    max_message_size: ByteSize = Field(
        default=ByteSize(200_000_000),
        gt=0,
        description="Maximum size in bytes of one Base64 payload embedded in a message. Raw files and pre-uploaded references are excluded.",
    )
    max_files_per_message: PositiveInt = Field(
        default=16,
        description="Maximum number of distinct attachments referenced by one message.",
    )
    generate_thumbnails: bool = Field(
        default=True,
        description="Generate thumbnails from original images, videos and PDFs. Chat channels still use platform-provided thumbnails when disabled.",
    )


class OctomateConfig(BaseSettings):
    """The deployment's settings: what the config home's files and the `OCTOMATE__`
    environment validate into."""

    model_config = SettingsConfigDict(
        env_prefix="OCTOMATE__",
        env_nested_delimiter="__",
        env_file=".env",
        nested_model_default_partial_update=True,
        hide_input_in_errors=True,
        extra="ignore",
    )

    host: IPvAnyAddress = IPv4Address("127.0.0.1")
    port: Annotated[int, Field(ge=1, le=65535)] = 8000

    files: FileConfig = Field(default_factory=FileConfig)
    attachments: AttachmentConfig = Field(default_factory=AttachmentConfig)
    artifacts: ArtifactConfig = Field(
        default_factory=ArtifactConfig,
        description="Shared artifact viewer path and isolated browser sandbox origin.",
    )

    tentacles: dict[str, TentacleConfigVariant] = Field(
        default_factory=dict,
        description="Tentacles keyed by deployment ID, with type selecting the implementation. "
        "The ID is shared by routing, channel profiles, and MCP installation. "
        "Claude, Codex, and DeepSeek must use their type as the ID.",
    )
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    logfire: LogfireConfig = Field(default_factory=LogfireConfig)
    providers: ProvidersConfig = Field(default_factory=ProvidersConfig, repr=False)
    oauth: OAuthConfig = Field(default_factory=OAuthConfig)
    auth: AuthConfig | None = Field(
        default=None,
        description="Local account credentials; required to sign in to Trunkline.",
    )
    habitats: dict[HabitatName, HabitatConfig] = Field(
        default_factory=lambda: dict[HabitatName, HabitatConfig](
            native=NativeHabitatConfig()
        ),
        description="Named execution habitats selected by agent tentacles. Each name owns a separate pool of user runtimes; agents selecting the same name share that pool.",
    )

    @model_validator(mode="after")
    def validate_agent_habitats(self) -> Self:
        for name, agent in self.tentacles.items():
            if not isinstance(agent, AgentConfig) or not agent.enabled:
                continue
            selection = agent.habitat
            if selection.name not in self.habitats:
                raise ValueError(
                    f"Agent {name!r} selects unknown habitat {selection.name!r}"
                )
            habitat = self.habitats[selection.name]
            if selection.mode is None:
                continue
            if selection.mode not in habitat.modes:
                raise ValueError(
                    f"Habitat {selection.name!r} disables {selection.mode} mode required by agent {name!r}"
                )
        return self

    @field_validator("tentacles")
    @classmethod
    def validate_unique_agent_runtimes(
        cls, tentacles: dict[str, TentacleConfigVariant]
    ) -> dict[str, TentacleConfigVariant]:
        """CLI harness IDs match their types; other fixed-route runtimes are unique."""
        fixed_harnesses = {"claude", "codex", "deepseek"}
        runtimes: set[str] = set()
        for tentacle_id, tentacle in tentacles.items():
            if tentacle.type in fixed_harnesses and tentacle_id != tentacle.type:
                raise ValueError(
                    f"{tentacle.type!r} tentacle must use ID {tentacle.type!r}"
                )
            if tentacle_id in fixed_harnesses and tentacle.type != tentacle_id:
                raise ValueError(
                    f"tentacle ID {tentacle_id!r} is reserved for type {tentacle_id!r}"
                )
            if isinstance(tentacle, AcpAgentConfig):
                continue
            if isinstance(tentacle, AgentConfig | AcpChannelConfig):
                if tentacle.type in runtimes:
                    raise ValueError(f"duplicate tentacle runtime {tentacle.type!r}")
                runtimes.add(tentacle.type)
        return tentacles

    @model_validator(mode="after")
    def validate_model_providers(self) -> Self:
        configured = {entry.name: entry for entry in self.providers.root}
        for agent in self.tentacles.values():
            if (
                isinstance(agent, CodexConfig)
                and agent.enabled
                and agent.provider is not None
            ):
                habitat = self.habitats[agent.habitat.name]
                if (agent.habitat.mode or habitat.modes[0]) == "hosted":
                    raise ValueError(
                        "Codex provider overrides are unavailable in hosted mode"
                    )
                if agent.provider not in configured:
                    raise ValueError(f"Unknown Codex provider {agent.provider!r}")
                agent.validate_provider(configured[agent.provider])
            if not isinstance(agent, InklingConfig):
                continue
            for model in [*agent.models, agent.naming_model]:
                if (
                    model
                    and model.provider is not None
                    and model.provider not in configured
                    and model.provider not in supported_providers
                ):
                    raise ValueError(
                        f"unsupported model provider prefix in {model.name!r}"
                    )
        return self

    @model_validator(mode="after")
    def validate_local_auth_host(self) -> Self:
        if (
            self.auth is not None
            and self.auth.local.enabled
            and not self.host.is_loopback
        ):
            raise ValueError("auth.local.enabled requires a loopback host")
        return self

    @model_validator(mode="after")
    def validate_oauth_configuration(self) -> Self:
        """Every enabled linked-account MCP tentacle stores credentials, and so does
        a channel with an OAuth client: one of them needs the key."""
        enabled = [
            f"tentacles.{name}"
            for name, server in self.tentacles.items()
            if isinstance(server, (OAuthMcpConfig, DiscoveredOAuthMcpConfig))
            and server.enabled
        ] + [
            f"tentacles.{name}.oauth"
            for name, channel in self.tentacles.items()
            if isinstance(
                channel, (SlackChannelConfig, DiscordChannelConfig, LarkChannelConfig)
            )
            and channel.oauth is not None
        ]
        if enabled and self.oauth.encryption_key is None:
            raise ValueError(
                f"oauth.encryption_key is required when {', '.join(enabled)} is enabled"
            )
        if self.oauth.callback_base_uri is None and any(
            isinstance(server, DiscoveredOAuthMcpConfig)
            or any(
                isinstance(flow, AuthorizationCodeFlowConfig) for flow in server.flows
            )
            for server in self.tentacles.values()
            if isinstance(server, (OAuthMcpConfig, DiscoveredOAuthMcpConfig))
            and server.enabled
        ):
            raise ValueError(
                "oauth.callback_base_uri is required for authorization-code MCPs"
            )
        return self

    @model_validator(mode="after")
    def validate_channel_agent_routes(self) -> Self:
        """Every channel binding must name an enabled, configured agent."""
        configured = {
            name
            for name, tentacle in self.tentacles.items()
            if isinstance(tentacle, AgentConfig) and tentacle.enabled
        }
        errors: list[InitErrorDetails] = []
        for channel_id, channel in self.tentacles.items():
            if not isinstance(channel, ChannelConfig):
                continue
            for index, agent_id in enumerate(channel.agents):
                if agent_id not in configured:
                    errors.append(
                        InitErrorDetails(
                            type=PydanticCustomError(
                                "channel_agent_route",
                                "{agent} does not match a configured agent tentacle",
                                {"agent": repr(agent_id)},
                            ),
                            loc=("tentacles", channel_id, "agents", index),
                            input=agent_id,
                        )
                    )
        if errors:
            raise ValidationError.from_exception_data(type(self).__name__, errors)
        return self

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # One source over the whole search: packaged defaults, then the config
        # home's files. Read at call time rather than declared in `model_config`,
        # because the home depends on the environment and the working directory —
        # both of which a test moves after this class is imported.
        yaml_settings = YamlConfigSettingsSource(settings_cls, yaml_file=config_files())
        return (
            init_settings,
            env_settings,
            yaml_settings,
            dotenv_settings,
            file_secret_settings,
        )
