from __future__ import annotations

import importlib
import logging
import os
from base64 import urlsafe_b64encode
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import APIRouter
from fastapi.routing import APIWebSocketRoute, iter_route_contexts
from mcp.server.streamable_http import StreamableHTTPServerTransport
from pydantic import ValidationError
from yarl import URL

from octomate import Octomate
from octomate.config import (
    AcpChannelConfig,
    AgentModelConfig,
    BareMcpConfig,
    ChannelConfig,
    ClaudeCodeConfig,
    CodexConfig,
    DeepseekConfig,
    DiscordChannelConfig,
    DiscordStreamConfig,
    DiscoveredOAuthMcpConfig,
    GithubConfig,
    InklingConfig,
    LarkChannelConfig,
    ModelConfig,
    NapcatChannelConfig,
    OAuthMcpConfig,
    OctomateConfig,
    SlackChannelConfig,
)
from octomate.config.agents import AgentConfig, CodexReasoningEffort, CodexRuntimeConfig
from octomate.config.base import CONFIG_FILES, DEFAULTS_DIR, config_home
from octomate.config.channels import SLACK_MCP_SCOPES, FastapiChannelConfig
from octomate.config.database import DatabaseSettings, database_settings
from octomate.config.observability import (
    LogfireExporterConfig,
    OtlpExporterConfig,
    TelemetryConfig,
)
from octomate.config.trunkline import TrunklineConfig
from octomate.schemas.agent import AgentChoice
from octomate.tentacles.acp.base import AcpAgentTentacle
from octomate.tentacles.acp.channel import AcpChannelTentacle
from octomate.tentacles.base import Tentacle
from octomate.tentacles.github import GithubTentacle
from octomate.types.json import JsonObject
from octomate.types.model import ModelMeta
from tentacles.claude.base import ClaudeTentacle
from tentacles.codex.base import CodexTentacle
from tentacles.codex.client import SharedCodex
from tentacles.deepseek.base import DeepseekTentacle
from tests.support.agents import FakeAgent
from tests.support.config import ISOLATED_HOME
from tests.support.mcp import configured_mcp
from tests.support.users import auth_config

IN_MEMORY_DB_URL = "sqlite+aiosqlite:///:memory:"


def test_the_suite_never_reads_the_developers_config() -> None:
    """`./.octomate/` and `~/.octomate/` are gitignored, so anything they carry — half
    a channel's secrets — would make a result depend on the machine. The
    session fixture points `OCTOMATE_HOME` at `tests/config/` and clears the
    environment; this is what notices if either half stops."""

    assert config_home() == ISOLATED_HOME
    # `OCTOMATE_DB_URL` is the harness's own and stays; only the home joins it.
    assert sorted(name for name in os.environ if name.startswith("OCTOMATE")) == [
        "OCTOMATE_DB_URL",
        "OCTOMATE_HOME",
    ]

    live = OctomateConfig()
    assert live.tentacles == {}


def test_an_explicit_home_wins_over_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`OCTOMATE_HOME` is obeyed as given, without probing for a config file.

    That is what lets it isolate absolutely — the suite's own home declares nothing,
    and an explicit home that had to prove itself first would silently fall through
    to `./.octomate/` and read the developer's deployment instead.
    """
    monkeypatch.setenv("OCTOMATE_HOME", str(tmp_path))
    assert config_home() == tmp_path
    assert list(tmp_path.iterdir()) == []
    assert OctomateConfig().tentacles == {}


def test_a_home_is_discovered_only_when_it_holds_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Absent `OCTOMATE_HOME`, the project's `./.octomate/config/` is preferred over
    the machine's `~/.octomate/config/` — but only once it holds config. Every
    checkout has a `./.octomate/` for the database and `cli.toml`, and neither of
    those must make it shadow the machine's deployment."""
    user_home = tmp_path / "home" / ".octomate" / "config"
    user_home.mkdir(parents=True)
    (user_home / "octomate.yaml").write_text("port: 9001\n")
    project_home = tmp_path / "project" / ".octomate" / "config"
    project_home.mkdir(parents=True)
    (tmp_path / "project" / ".octomate" / "cli.toml").write_text(
        'url = "http://127.0.0.1:8000"\n'
    )

    monkeypatch.delenv("OCTOMATE_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path / "project")

    # Data-only, so the machine's home still wins.
    assert config_home() == user_home
    assert OctomateConfig().port == 9001

    # One config file is enough to claim it, and it replaces rather than merges.
    (project_home / "octomate.yaml").write_text("host: 0.0.0.0\n")
    assert config_home() == project_home
    config = OctomateConfig()
    assert str(config.host) == "0.0.0.0"
    assert config.port == 8000


def test_the_suite_never_points_at_the_real_database() -> None:
    """`database_settings` is built when its module is imported, before any fixture
    exists, so pyproject's `env` is the only thing that can move it. A test that
    forgets `in_memory_engine` must reach memory, not `.octomate/octomate.db`."""

    assert database_settings.db_url == IN_MEMORY_DB_URL
    # And one built during the run, which is what the singleton alone would miss.
    assert DatabaseSettings().db_url == IN_MEMORY_DB_URL


def test_the_packaged_defaults_are_a_valid_deployment() -> None:
    """The defaults under `octomate/config/defaults/` are the floor beneath every
    config home, so they have to validate on their own — a home that declares only
    `channels:` still loads the rest of them. They used to ship `~` placeholders that
    could not, which only went unnoticed because a deployment replaced the file
    whole; the suite runs on them now, which is what keeps them honest."""

    assert set(CONFIG_FILES) == {path.name for path in DEFAULTS_DIR.glob("*.yaml")}

    config = OctomateConfig()
    # Nothing is turned on: no agent, no channel, no provider. Which LLM an
    # operator holds keys for is not guessable, so the defaults decline to guess.
    assert config.tentacles == {}
    assert config.providers.root == []
    assert config.auth is None


def test_tentacles_preserve_types_ids_and_serialization() -> None:
    config = OctomateConfig(
        tentacles={
            "codex": CodexConfig(),
            "claude": ClaudeCodeConfig(enabled=False),
            "inkling": InklingConfig(models=[ModelConfig(name="openai:gpt-4o")]),
            "bridge": AcpChannelConfig(),
        }
    )
    serialized = config.model_dump(mode="json")
    assert list(serialized["tentacles"]) == ["codex", "claude", "inkling", "bridge"]
    assert serialized["tentacles"]["claude"]["type"] == "claude"
    assert serialized["tentacles"]["claude"]["enabled"] is False
    assert not {"agents", "channels", "mcp"} & serialized.keys()
    restored = OctomateConfig.model_validate_json(config.model_dump_json())
    assert restored.tentacles == config.tentacles


@pytest.mark.parametrize("enabled", [True, False])
def test_tentacles_reject_duplicate_acp_channels(enabled: bool) -> None:
    with pytest.raises(ValidationError, match="duplicate tentacle runtime 'acp'"):
        OctomateConfig.model_validate(
            {
                "tentacles": {
                    "first": {"type": "acp"},
                    "second": {"type": "acp", "enabled": enabled},
                }
            }
        )


@pytest.mark.parametrize(
    ("runtime", "payload"),
    [
        ("claude", {"type": "claude"}),
        ("codex", {"type": "codex"}),
        ("deepseek", {"type": "deepseek"}),
        ("inkling", {"type": "inkling", "models": [{"name": "openai:gpt-4o"}]}),
    ],
)
@pytest.mark.parametrize("enabled", [True, False])
def test_agent_ids_are_fixed(runtime: str, payload: JsonObject, enabled: bool) -> None:
    entry = {**payload, "enabled": enabled}
    config = OctomateConfig.model_validate({"tentacles": {runtime: entry}})
    assert config.tentacles[runtime].type == runtime
    with pytest.raises(ValidationError, match=f"must use ID '{runtime}'"):
        OctomateConfig.model_validate({"tentacles": {"coding": entry}})
    with pytest.raises(ValidationError, match=f"must use ID '{runtime}'"):
        OctomateConfig.model_validate(
            {
                "tentacles": {
                    runtime: payload,
                    "second": entry,
                }
            }
        )


def test_channels_route_to_named_agent_tentacles() -> None:
    config = OctomateConfig.model_validate(
        {
            "tentacles": {
                "codex": {"type": "codex"},
                "claude": {"type": "claude", "enabled": False},
                "web": {"type": "fastapi", "agents": ["codex"]},
            }
        }
    )
    assert isinstance(config.tentacles["codex"], CodexConfig)
    web = config.tentacles["web"]
    assert isinstance(web, ChannelConfig)
    assert web.agents == ["codex"]


@pytest.mark.parametrize("target", ["missing", "web", "claude"])
def test_channels_reject_missing_non_agent_or_disabled_routes(target: str) -> None:
    with pytest.raises(ValidationError, match="does not match a configured agent"):
        OctomateConfig.model_validate(
            {
                "tentacles": {
                    "claude": {"type": "claude", "enabled": False},
                    "web": {"type": "fastapi", "agents": [target]},
                }
            }
        )


def test_channel_config_parses_supported_channels() -> None:
    config = OctomateConfig.model_validate(
        {
            "tentacles": {
                "inkling": {"type": "inkling", "models": [{"name": "openai:gpt-4o"}]},
                "slack": {
                    "type": "slack",
                    "agents": ["inkling"],
                    "app_id": "A-test",
                    "bot_token": "xoxb-test",
                    "app_token": "xapp-test",
                },
                "lark": {
                    "type": "lark",
                    "agents": ["inkling"],
                    "app_id": "cli-test",
                    "app_secret": "secret",
                },
                "napcat": {
                    "type": "napcat",
                    "agents": ["inkling"],
                    "ws_url": "ws://127.0.0.1:3001",
                    "http_url": "http://127.0.0.1:3000",
                },
                "discord": {
                    "type": "discord",
                    "agents": ["inkling"],
                    "bot_token": "discord-test",
                },
            }
        }
    )

    assert isinstance(config.tentacles["slack"], SlackChannelConfig)
    assert isinstance(config.tentacles["lark"], LarkChannelConfig)
    assert isinstance(config.tentacles["napcat"], NapcatChannelConfig)
    assert isinstance(config.tentacles["discord"], DiscordChannelConfig)
    assert isinstance(config.tentacles["discord"].stream, DiscordStreamConfig)
    assert config.tentacles["slack"].stream.flush_interval == 0.2
    assert config.tentacles["slack"].stream.min_chars == 20
    assert config.tentacles["lark"].stream.flush_interval == 0.2
    assert config.tentacles["lark"].stream.min_chars == 20
    assert config.tentacles["napcat"].stream.enabled is False
    assert config.tentacles["discord"].stream.enabled is False
    assert config.tentacles["discord"].stream.flush_interval == 0.2


def test_inkling_request_limit_defaults_to_256() -> None:
    assert (
        InklingConfig(models=[ModelConfig(name="openai:gpt-4o")]).request_limit == 256
    )


def test_inkling_request_limit_must_be_positive() -> None:
    with pytest.raises(ValidationError):
        InklingConfig.model_validate(
            {
                "models": [{"name": "deepseek:deepseek-v4-pro"}],
                "request_limit": 0,
            }
        )


def test_channel_config_binds_agents_without_models() -> None:
    config = OctomateConfig.model_validate(
        {
            "tentacles": {
                "inkling": {"type": "inkling", "models": [{"name": "openai:gpt-4o"}]},
                "claude": {
                    "type": "claude",
                },
                "codex": {
                    "type": "codex",
                },
                "slack": {
                    "type": "slack",
                    "app_id": "A-test",
                    "bot_token": "xoxb-test",
                    "app_token": "xapp-test",
                    "agents": [
                        "inkling",
                        "claude",
                        "codex",
                    ],
                },
            }
        }
    )

    assert isinstance(config.tentacles["slack"], SlackChannelConfig)
    assert config.tentacles["slack"].agents == [
        "inkling",
        "claude",
        "codex",
    ]


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        (None, "https://api.openai.com/v1"),
        ("https://work.example/v1/", "https://work.example/v1"),
    ],
)
def test_codex_uses_named_provider_for_native_app_server(
    monkeypatch: pytest.MonkeyPatch,
    base_url: str | None,
    expected: str,
) -> None:
    application = importlib.import_module("octomate.app")
    monkeypatch.setenv("OCTOMATE__PROVIDERS__WORK__API_KEY", "private-test-key")
    config = OctomateConfig.model_validate(
        {
            "providers": {
                "other": {"type": "openai", "api_key": "wrong-key"},
                "work": {"type": "openai", "base_url": base_url},
            },
            "tentacles": {"codex": {"type": "codex"}},
        }
    )
    monkeypatch.setattr(application, "config", config)
    with patch("logfire.configure"), patch("logging.basicConfig"):
        host = application.create_app()
    agent = host.agents["codex"]
    assert isinstance(agent, CodexTentacle)
    assert "provider" not in host.users.defaults["agents"]["codex"]
    assert agent.ink.pool.core_client.provider is None
    pool = agent.ink.pool
    client = SharedCodex(
        pool.config,
        handler=pool.handle_request,
        instrument=False,
        provider=host.providers.get("work"),
    )
    runtime = client.transport.config
    assert "private-test-key" not in repr(runtime.env)
    assert "private-test-key" not in repr(config)
    assert "private-test-key" not in repr(runtime.config_overrides)
    assert 'model_provider="octomate-work"' in runtime.config_overrides
    assert 'model_providers.octomate-work.name="work"' in runtime.config_overrides
    assert (
        f'model_providers.octomate-work.base_url="{expected}"'
        in runtime.config_overrides
    )
    assert 'cli_auth_credentials_store="ephemeral"' in runtime.config_overrides
    assert (
        "model_providers.octomate-work.requires_openai_auth=true"
        in runtime.config_overrides
    )
    assert (
        'model_providers.octomate-work.wire_api="responses"' in runtime.config_overrides
    )


@pytest.mark.parametrize(
    ("entry", "reason"),
    [
        ({"type": "openai", "name": "other"}, "Unknown provider"),
        ({"type": "openai-chat"}, "Responses"),
        ({"type": "anthropic"}, "Responses"),
        ({"type": "bedrock"}, "Responses"),
        ({"type": "openai"}, "requires an API key"),
        (
            {
                "type": "openai",
                "api_key": "private-key",
                "base_url": "https://example.org?key=private-token",
            },
            "query parameters",
        ),
    ],
)
def test_codex_rejects_invalid_assignments(entry: dict[str, str], reason: str) -> None:
    config = OctomateConfig.model_validate({"providers": [{"name": "work", **entry}]})
    host = Octomate(config=config)
    agent = FakeAgent(id="codex", config=CodexConfig(), octomate=host)
    agent.permission_modes = CodexTentacle.permission_modes
    host.connect(agent)
    preferences = host.users.defaults["agents"]["codex"].copy()
    preferences["provider"] = "work"
    with pytest.raises(ValueError, match=reason) as error:
        host.invocations.validate(agent, preferences, saved=False)
    assert "private-" not in str(error.value)


@pytest.mark.parametrize(
    ("modes", "mode"),
    [
        (["workspace", "hosted"], None),
        (["hosted", "workspace"], "workspace"),
        (["hosted", "workspace"], None),
    ],
)
def test_codex_accepts_a_named_provider_for_srt_execution(
    modes: list[str], mode: str | None
) -> None:
    config = OctomateConfig.model_validate(
        {
            "providers": [{"type": "openai", "api_key": "private-key"}],
            "habitats": {
                "tools": {"type": "srt", "reh_dir": "/runtime", "modes": modes}
            },
            "tentacles": {
                "codex": {
                    "type": "codex",
                    "habitat": {"name": "tools", "mode": mode},
                }
            },
        }
    )
    application = importlib.import_module("octomate.app")
    host = Octomate(config=config)
    tentacle = host.connect(
        application.build_tentacle("codex", config.tentacles["codex"], host)
    )
    assert isinstance(tentacle, CodexTentacle)
    options = host.invocations.options(tentacle)
    (catalog,) = options["catalogs"]
    assert options["default"]["habitat"].mode == "workspace"
    assert (
        AgentChoice(habitat=options["default"]["habitat"], provider="openai")
        in catalog["choices"]
    )


@pytest.mark.parametrize(
    "habitat",
    [
        {"type": "sbx", "image": "example.org/octomate@sha256:" + "a" * 64},
        {"type": "srt", "reh_dir": "/runtime"},
    ],
)
@pytest.mark.parametrize(
    ("implementation", "provider"),
    [(CodexTentacle, "openai"), (ClaudeTentacle, "anthropic")],
)
def test_rejects_insecure_hosted_providers(
    habitat: dict[str, str],
    implementation: type[CodexTentacle | ClaudeTentacle],
    provider: str,
) -> None:
    agent = implementation.type
    config = OctomateConfig.model_validate(
        {
            "providers": [
                {
                    "type": provider,
                    "api_key": "private-key",
                    "base_url": "http://example.org/v1",
                }
            ],
            "habitats": {"guest": habitat},
            "tentacles": {
                agent: {
                    "type": agent,
                    "habitat": {"name": "guest", "mode": "hosted"},
                }
            },
        }
    )
    settings = config.tentacles[agent]
    assert isinstance(settings, AgentConfig)
    host = Octomate(config=config)
    tentacle = FakeAgent(id=agent, config=settings, octomate=host)
    tentacle.permission_modes = implementation.permission_modes
    host.connect(tentacle)
    preferences = host.users.defaults["agents"][agent].copy()
    preferences["provider"] = provider
    with pytest.raises(ValueError, match="HTTPS"):
        host.invocations.validate(tentacle, preferences, saved=False)


@pytest.mark.parametrize("provider", [None, "openai"])
def test_hosted_codex_accepts_guest_login_or_a_named_provider(
    provider: str | None,
) -> None:
    config = OctomateConfig.model_validate(
        {
            "habitats": {
                "managed": {
                    "type": "sbx",
                    "image": "example.org/octomate@sha256:" + "a" * 64,
                }
            },
            "providers": [{"type": "openai", "api_key": "synthetic"}],
            "tentacles": {
                "codex": {
                    "type": "codex",
                    "habitat": {"name": "managed"},
                }
            },
        }
    )
    settings = config.tentacles["codex"]
    assert isinstance(settings, CodexConfig)
    host = Octomate(config=config)
    agent = FakeAgent(id="codex", config=settings, octomate=host)
    agent.permission_modes = CodexTentacle.permission_modes
    host.connect(agent)
    preferences = host.users.defaults["agents"]["codex"].copy()
    if provider is not None:
        preferences["provider"] = provider
    habitat, _ = host.invocations.validate(agent, preferences)
    assert habitat is host.habitats.pool("managed")


def test_codex_config_parses_sdk_runtime_config() -> None:
    config = CodexConfig.model_validate(
        {
            "runtime": {
                "codex_bin": "/opt/codex",
                "launch_args_override": [
                    "codex",
                    "app-server",
                    "--listen",
                    "stdio://",
                ],
                "config_overrides": ["model_provider=openai"],
                "cwd": "/repo",
                "env": {"CODEX_HOME": "/tmp/codex"},
                "client_name": "octomate-test",
                "client_title": "Octomate Test",
                "client_version": "test-version",
                "experimental_api": False,
            },
        }
    )

    assert isinstance(config.runtime, CodexRuntimeConfig)
    assert config.runtime.codex_bin == "/opt/codex"
    assert config.runtime.launch_args_override == (
        "codex",
        "app-server",
        "--listen",
        "stdio://",
    )
    assert config.runtime.config_overrides == ("model_provider=openai",)
    assert config.runtime.cwd == "/repo"
    assert config.runtime.env == {"CODEX_HOME": "/tmp/codex"}
    assert config.runtime.client_name == "octomate-test"
    assert config.runtime.client_title == "Octomate Test"
    assert config.runtime.client_version == "test-version"
    assert config.runtime.experimental_api is False


@pytest.mark.parametrize("effort", ["xhigh", "future-effort"])
def test_codex_config_accepts_sdk_thread_and_turn_settings(effort: str) -> None:
    config = CodexConfig.model_validate(
        {
            "permission_mode": "auto_review",
            "base_instructions": "stay concise",
            "developer_instructions": "work carefully",
            "ephemeral": True,
            "personality": "pragmatic",
            "effort": effort,
            "summary": "detailed",
        }
    )

    assert config.permission_mode == "auto_review"
    assert config.base_instructions == "stay concise"
    assert config.developer_instructions == "work carefully"
    assert config.ephemeral is True
    assert config.personality == "pragmatic"
    assert isinstance(config.effort, CodexReasoningEffort)
    assert config.effort.value == effort
    assert config.model_dump(mode="json")["effort"] == effort
    assert config.summary == "detailed"


def test_codex_config_validates_sdk_setting_names() -> None:
    with pytest.raises(ValidationError, match="Input should be"):
        CodexConfig.model_validate(
            {
                "permission_mode": "never",
                "summary": "verbose",
                "personality": "spicy",
            }
        )


def test_deepseek_config_defaults_to_the_shipped_shape() -> None:
    config = DeepseekConfig()

    assert config.permission_mode is None
    assert config.native.executable == "dsh"
    # Octomate's runtime uses a separate port from native dsh's 3080.
    assert (config.native.host, config.native.port) == ("127.0.0.1", 3081)
    # dsh's own default home, expanded like any configured value.
    assert config.native.dsh_home == Path("~/.dsh").expanduser()


@pytest.mark.parametrize("settings", [CodexConfig, ClaudeCodeConfig, DeepseekConfig])
def test_agent_config_does_not_pin_a_provider(settings: type[AgentConfig]) -> None:
    config = settings.model_validate({"provider": "work"})
    assert "provider" not in config.model_dump()


def test_deepseek_config_keeps_native_settings_nested() -> None:
    config = DeepseekConfig.model_validate(
        {
            "native": {
                "host": "localhost",
                "port": 4090,
                "executable": "/native/bin/dsh",
                "dsh_home": "~/native-dsh",
            }
        }
    )
    assert config.model_dump(mode="json")["native"] == {
        "host": "localhost",
        "port": 4090,
        "executable": "/native/bin/dsh",
        "dsh_home": str(Path("~/native-dsh").expanduser()),
    }


@pytest.mark.parametrize("name", ["host", "port", "executable", "dsh_home"])
def test_deepseek_config_ignores_flat_native_settings(name: str) -> None:
    config = DeepseekConfig.model_validate({name: "obsolete"})
    assert config.native == DeepseekConfig().native
    assert name not in config.model_dump()


def test_deepseek_config_accepts_deployment_permission_names() -> None:
    config = DeepseekConfig.model_validate({"permission_mode": "read-only-audit"})
    assert config.permission_mode == "read-only-audit"


def test_deepseek_config_rejects_a_non_loopback_host() -> None:
    # The /api gateway has no auth and a started child binds loopback, so a
    # remote host is refused at load rather than failing at attach time.
    with pytest.raises(ValidationError, match="Input should be"):
        DeepseekConfig.model_validate({"native": {"host": "dsh.example"}})


@pytest.mark.parametrize(
    "url",
    [
        "https://user:password@dsh.example",
        "https://dsh.example/nested",
        "https://dsh.example/?token=secret",
        "https://dsh.example/#fragment",
    ],
)
def test_deepseek_browser_url_requires_an_origin(url: str) -> None:
    with pytest.raises(ValidationError, match="browser_url must be an origin"):
        DeepseekConfig.model_validate({"browser_url": url})


def test_channel_agent_routes_must_reference_configured_agent() -> None:
    with pytest.raises(ValidationError) as exc_info:
        OctomateConfig.model_validate(
            {
                "tentacles": {
                    "inkling": {
                        "type": "inkling",
                        "models": [{"name": "openai:gpt-4o"}],
                    },
                    "slack": {
                        "type": "slack",
                        "app_id": "A-test",
                        "bot_token": "xoxb-test",
                        "app_token": "xapp-test",
                        "agents": ["ghost"],
                    },
                }
            }
        )

    [error] = exc_info.value.errors()
    assert error["type"] == "channel_agent_route"
    assert error["loc"] == ("tentacles", "slack", "agents", 0)
    assert error["msg"] == "'ghost' does not match a configured agent tentacle"


def test_channel_agent_route_validation_reports_all_errors() -> None:
    with pytest.raises(ValidationError) as exc_info:
        OctomateConfig.model_validate(
            {
                "tentacles": {
                    "inkling": {
                        "type": "inkling",
                        "models": [{"name": "openai:gpt-4o"}],
                    },
                    "claude": {
                        "type": "claude",
                    },
                    "slack": {
                        "type": "slack",
                        "app_id": "A-test",
                        "bot_token": "xoxb-test",
                        "app_token": "xapp-test",
                        "agents": [
                            "ghost",
                            "inkling",
                            "claude",
                        ],
                    },
                    "lark": {
                        "type": "lark",
                        "enabled": False,
                        "app_id": "cli-test",
                        "app_secret": "secret",
                        "agents": [
                            "nobody",
                        ],
                    },
                }
            },
        )

    errors = {tuple(error["loc"]): error["msg"] for error in exc_info.value.errors()}
    assert errors == {
        (
            "tentacles",
            "slack",
            "agents",
            0,
        ): "'ghost' does not match a configured agent tentacle",
        (
            "tentacles",
            "lark",
            "agents",
            0,
        ): "'nobody' does not match a configured agent tentacle",
    }


def test_disabled_channel_agent_routes_are_validated() -> None:
    with pytest.raises(ValidationError) as exc_info:
        OctomateConfig.model_validate(
            {
                "tentacles": {
                    "slack": {
                        "type": "slack",
                        "enabled": False,
                        "app_id": "A-test",
                        "bot_token": "xoxb-test",
                        "app_token": "xapp-test",
                        "agents": ["ghost"],
                    }
                }
            }
        )

    [error] = exc_info.value.errors()
    assert error["loc"] == ("tentacles", "slack", "agents", 0)
    assert error["msg"] == "'ghost' does not match a configured agent tentacle"


def test_channel_claude_route_requires_claude_agent_config() -> None:
    with pytest.raises(ValidationError) as exc_info:
        OctomateConfig.model_validate(
            {
                "tentacles": {
                    "inkling": {
                        "type": "inkling",
                        "models": [{"name": "openai:gpt-4o"}],
                    },
                    "slack": {
                        "type": "slack",
                        "app_id": "A-test",
                        "bot_token": "xoxb-test",
                        "app_token": "xapp-test",
                        "agents": ["claude"],
                    },
                }
            }
        )

    [error] = exc_info.value.errors()
    assert error["loc"] == ("tentacles", "slack", "agents", 0)
    assert error["msg"] == "'claude' does not match a configured agent tentacle"


def test_channel_claude_route_requires_enabled_agent_config() -> None:
    with pytest.raises(ValidationError) as exc_info:
        OctomateConfig.model_validate(
            {
                "tentacles": {
                    "inkling": {
                        "type": "inkling",
                        "models": [{"name": "openai:gpt-4o"}],
                    },
                    "claude": {
                        "type": "claude",
                        "enabled": False,
                    },
                    "slack": {
                        "type": "slack",
                        "app_id": "A-test",
                        "bot_token": "xoxb-test",
                        "app_token": "xapp-test",
                        "agents": ["claude"],
                    },
                }
            },
        )
    [error] = exc_info.value.errors()
    assert error["loc"] == ("tentacles", "slack", "agents", 0)
    assert error["msg"] == "'claude' does not match a configured agent tentacle"


def test_channel_codex_route_requires_enabled_agent_config() -> None:
    with pytest.raises(ValidationError) as exc_info:
        OctomateConfig.model_validate(
            {
                "tentacles": {
                    "inkling": {
                        "type": "inkling",
                        "models": [{"name": "openai:gpt-4o"}],
                    },
                    "codex": {
                        "type": "codex",
                        "enabled": False,
                    },
                    "slack": {
                        "type": "slack",
                        "app_id": "A-test",
                        "bot_token": "xoxb-test",
                        "app_token": "xapp-test",
                        "agents": ["codex"],
                    },
                }
            },
        )
    [error] = exc_info.value.errors()
    assert error["loc"] == ("tentacles", "slack", "agents", 0)
    assert error["msg"] == "'codex' does not match a configured agent tentacle"


def test_channel_deepseek_route_requires_enabled_agent_config() -> None:
    with pytest.raises(ValidationError) as exc_info:
        OctomateConfig.model_validate(
            {
                "tentacles": {
                    "inkling": {
                        "type": "inkling",
                        "models": [{"name": "openai:gpt-4o"}],
                    },
                    "deepseek": {
                        "type": "deepseek",
                        "enabled": False,
                    },
                    "slack": {
                        "type": "slack",
                        "app_id": "A-test",
                        "bot_token": "xoxb-test",
                        "app_token": "xapp-test",
                        "agents": ["deepseek"],
                    },
                }
            },
        )
    [error] = exc_info.value.errors()
    assert error["loc"] == ("tentacles", "slack", "agents", 0)
    assert error["msg"] == "'deepseek' does not match a configured agent tentacle"


def test_oauth_mcp_accepts_provider_defined_scopes() -> None:
    config = configured_mcp().model_dump(mode="json")
    config["scopes"] = ["custom:read", "custom:write"]
    assert OAuthMcpConfig.model_validate(config).scopes == [
        "custom:read",
        "custom:write",
    ]


def test_config_parses_each_mcp_tentacle_type() -> None:
    config = OctomateConfig.model_validate(
        {
            "tentacles": {
                "github": configured_mcp(client_id="Iv1.test"),
                "linear": {
                    "type": "bare",
                    "url": "https://mcp.linear.app/mcp",
                    "token": "lin_test",
                },
            },
            "oauth": {"encryption_key": "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8="},
        }
    )

    github = config.tentacles["github"]
    assert isinstance(github, OAuthMcpConfig)
    assert github.enabled is True
    assert github.client_id == "Iv1.test"
    assert github.scopes == ["tools:read"]
    assert str(github.url) == "https://mcp.example/mcp"

    linear = config.tentacles["linear"]
    assert isinstance(linear, BareMcpConfig)
    assert linear.enabled is True
    assert linear.url == "https://mcp.linear.app/mcp"


@pytest.mark.parametrize("kind", ["oauth", "github"])
def test_a_linked_account_needs_the_encryption_key(kind: str) -> None:
    # The tokens it stores are what the key protects; a bare server stores none.
    OctomateConfig.model_validate(
        {
            "tentacles": {
                "notion": {
                    "type": "bare",
                    "url": "https://mcp.notion.com/mcp",
                    "token": "ntn_x",
                }
            }
        }
    )
    with pytest.raises(
        ValidationError,
        match=r"oauth\.encryption_key is required when tentacles\.github",
    ):
        OctomateConfig.model_validate(
            {
                "tentacles": {
                    "github": configured_mcp(client_id="Iv1.test").model_dump(
                        mode="json"
                    )
                    | {"type": kind, "url": "https://api.githubcopilot.com/mcp"}
                }
            }
        )


def test_mcp_server_token_comes_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Structure in YAML, secret in the environment: the key names the env var.
    monkeypatch.setenv("OCTOMATE__TENTACLES__LINEAR__TOKEN", "lin_from_env")

    config = OctomateConfig.model_validate(
        {"tentacles": {"linear": {"type": "bare", "url": "https://mcp.linear.app/mcp"}}}
    )

    linear = config.tentacles["linear"]
    assert isinstance(linear, BareMcpConfig)
    assert linear.token is not None
    assert linear.token.get_secret_value() == "lin_from_env"


def test_oauth_mcp_settings_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # `type` too: it is the discriminator, so without it the block resolves to no
    # tentacle at all — the local octomate.yaml used to supply it by accident.
    monkeypatch.setenv("OCTOMATE__TENTACLES__GITHUB__TYPE", "oauth")
    monkeypatch.setenv("OCTOMATE__TENTACLES__GITHUB__URL", "https://mcp.example/mcp")
    monkeypatch.setenv(
        "OCTOMATE__TENTACLES__GITHUB__FLOWS",
        '[{"type": "device", "device_authorization_endpoint": "https://auth.example/device", "token_endpoint": "https://auth.example/token"}]',
    )
    monkeypatch.setenv("OCTOMATE__TENTACLES__GITHUB__CLIENT_ID", "Iv1.env")
    monkeypatch.setenv(
        "OCTOMATE__OAUTH__ENCRYPTION_KEY",
        "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=",
    )

    config = OctomateConfig()

    github = config.tentacles["github"]
    assert isinstance(github, OAuthMcpConfig)
    assert github.client_id == "Iv1.env"
    assert config.oauth.encryption_key is not None


def test_channel_stream_config_uses_partial_defaults_from_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "tentacles.yaml").write_text(
        """
tentacles:
  inkling:
    type: inkling
    models:
      - name: openai:gpt-4o
  slack:
    type: slack
    agents: [inkling]
    app_id: A-test
    bot_token: xoxb-test
    app_token: xapp-test
    stream:
      enabled: false
  lark:
    type: lark
    agents: [inkling]
    app_id: cli-test
    app_secret: secret
    stream:
      enabled: false
  napcat:
    type: napcat
    agents: [inkling]
    ws_url: ws://127.0.0.1:3001
    http_url: http://127.0.0.1:3000
    stream:
      flush_interval: 0.3
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("OCTOMATE_HOME", str(tmp_path))

    config = OctomateConfig()

    assert isinstance(config.tentacles["slack"], SlackChannelConfig)
    assert config.tentacles["slack"].stream.enabled is False
    assert config.tentacles["slack"].stream.flush_interval == 0.2
    assert config.tentacles["slack"].stream.min_chars == 20

    assert isinstance(config.tentacles["lark"], LarkChannelConfig)
    assert config.tentacles["lark"].stream.enabled is False
    assert config.tentacles["lark"].stream.flush_interval == 0.2
    assert config.tentacles["lark"].stream.min_chars == 20

    assert isinstance(config.tentacles["napcat"], NapcatChannelConfig)
    assert config.tentacles["napcat"].stream.enabled is False
    assert config.tentacles["napcat"].stream.flush_interval == 0.3


def test_telemetry_instrumentation_defaults_off() -> None:
    """Library auto-instrumentation is opt-in per library: a fresh config traces
    nothing but Octomate's own spans. A default flipping on here silently turns
    every HTTP request / SQL statement / model call into span volume."""
    telemetry = TelemetryConfig()
    assert telemetry.exporter is None
    assert not telemetry.instrument.pydantic_ai
    assert not telemetry.instrument.httpx
    assert not telemetry.instrument.sqlalchemy


def test_telemetry_exporters_load_from_observability_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOMATE_HOME", str(tmp_path))
    assert OctomateConfig().telemetry.exporter is None

    (tmp_path / "observability.yaml").write_text(
        "telemetry:\n"
        "  service_name: octomate-lab\n"
        "  exporter:\n"
        "    type: logfire\n"
        "    base_url: https://logfire-eu.pydantic.dev\n"
    )
    loaded = OctomateConfig().telemetry
    assert loaded.service_name == "octomate-lab"
    assert loaded.exporter == LogfireExporterConfig(
        base_url="https://logfire-eu.pydantic.dev"
    )

    (tmp_path / "observability.yaml").write_text(
        "telemetry:\n"
        "  exporter:\n"
        "    type: otlp\n"
        "    endpoint: http://127.0.0.1:4318/v1/traces\n"
    )
    loaded_otlp = OctomateConfig().telemetry
    assert loaded_otlp.exporter == OtlpExporterConfig(
        endpoint="http://127.0.0.1:4318/v1/traces"
    )


def test_model_metadata_does_not_assume_a_harness_effort_vocabulary() -> None:
    assert ModelMeta(description="anything").efforts == ()


@pytest.mark.parametrize(
    "config_type", [ClaudeCodeConfig, CodexConfig, DeepseekConfig, InklingConfig]
)
def test_agent_configs_do_not_declare_claims(
    config_type: type[ClaudeCodeConfig | CodexConfig | DeepseekConfig | InklingConfig],
) -> None:
    assert "claims" not in config_type.model_fields
    assert "model_meta" not in config_type.model_fields


def test_projects_are_not_deployment_configuration() -> None:
    assert "projects" not in OctomateConfig.model_fields
    assert "projects.yaml" not in CONFIG_FILES


def test_file_settings_load_from_yaml_and_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOMATE_HOME", str(tmp_path))
    defaults = OctomateConfig().files
    assert (
        defaults.unreferenced_retention
        == defaults.transcript_retention
        == timedelta(days=30)
    )
    (tmp_path / "octomate.yaml").write_text(
        "files:\n"
        "  max_file_size: 2MiB\n"
        "  generate_thumbnails: false\n"
        "  unreferenced_retention: P7D\n"
        "  transcript_retention: P14D\n"
    )
    files = OctomateConfig().files
    assert files.max_file_size == 2 * 1024**2
    assert not files.generate_thumbnails
    assert files.unreferenced_retention == timedelta(days=7)
    assert files.transcript_retention == timedelta(days=14)
    monkeypatch.setenv("OCTOMATE__FILES__UNREFERENCED_RETENTION", "PT12H")
    monkeypatch.setenv("OCTOMATE__FILES__MAX_FILE_SIZE", "1MiB")
    files = OctomateConfig().files
    assert files.max_file_size == 1024**2
    assert files.unreferenced_retention == timedelta(hours=12)
    assert files.transcript_retention == timedelta(days=14)
    monkeypatch.setenv("OCTOMATE__FILES__UNREFERENCED_RETENTION", "P0D")
    with pytest.raises(ValidationError, match="unreferenced_retention"):
        OctomateConfig()


def test_artifact_config_loads_from_yaml_and_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOMATE_HOME", str(tmp_path))
    assert OctomateConfig().artifacts.path == "/artifacts"
    assert OctomateConfig().artifacts.viewer_origin is None
    assert OctomateConfig().artifacts.sandbox_origin is None
    (tmp_path / "octomate.yaml").write_text(
        "artifacts:\n  path: /ui/artifacts\n"
        "  viewer_origin: https://console.example\n"
        "  sandbox_origin: https://sandbox.example\n"
    )
    config = OctomateConfig()
    assert config.artifacts.path == "/ui/artifacts"
    assert str(config.artifacts.viewer_origin) == "https://console.example/"
    assert str(config.artifacts.sandbox_origin) == "https://sandbox.example/"
    monkeypatch.setenv("OCTOMATE__ARTIFACTS__VIEWER_ORIGIN", "http://localhost:8000")
    monkeypatch.setenv("OCTOMATE__ARTIFACTS__SANDBOX_ORIGIN", "http://localhost:8001")
    config = OctomateConfig()
    assert config.artifacts.path == "/ui/artifacts"
    assert str(config.artifacts.viewer_origin) == "http://localhost:8000/"
    assert str(config.artifacts.sandbox_origin) == "http://localhost:8001/"
    monkeypatch.setenv("OCTOMATE__ARTIFACTS__PATH", "/generated")
    assert OctomateConfig().artifacts.path == "/generated"


@pytest.mark.parametrize("field", ["viewer_origin", "sandbox_origin"])
@pytest.mark.parametrize(
    "origin",
    [
        "https://sandbox.example/proxy",
        "https://user:secret@sandbox.example",
        "https://sandbox.example/?query=value",
        "https://sandbox.example/#fragment",
        "ftp://sandbox.example",
    ],
)
def test_artifact_origins_reject_non_origins(field: str, origin: str) -> None:
    with pytest.raises(ValidationError, match=field):
        OctomateConfig.model_validate({"artifacts": {field: origin}})


@pytest.mark.parametrize(
    "sandbox", ["https://console.example", "https://console.example:443/"]
)
def test_artifact_viewer_cannot_use_the_sandbox_origin(sandbox: str) -> None:
    with pytest.raises(ValidationError, match="viewer_origin must differ"):
        OctomateConfig.model_validate(
            {
                "artifacts": {
                    "viewer_origin": "https://console.example",
                    "sandbox_origin": sandbox,
                }
            }
        )


@pytest.mark.parametrize(
    "path",
    [
        "artifacts",
        "https://example.com/artifacts",
        "//example.com/artifacts",
        "/",
        "/artifacts/",
        "/../api",
        "/artifacts?mode=edit",
        "/artifacts#fragment",
    ],
)
def test_artifact_path_requires_a_root_relative_prefix(path: str) -> None:
    with pytest.raises(ValidationError, match=r"artifacts\.path"):
        OctomateConfig.model_validate({"artifacts": {"path": path}})


def test_only_desktop_opts_in_to_local_auth_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("ACCESS_TOKEN_SALT", "REFRESH_TOKEN_SALT", "API_KEY_SALT"):
        monkeypatch.setenv(f"OCTOMATE__AUTH__{name}", f"test-{name.lower()}")

    server = OctomateConfig()
    assert server.auth is not None
    assert server.auth.local.enabled is False

    desktop = Path(__file__).resolve().parents[1] / "desktop" / "config"
    monkeypatch.setenv("OCTOMATE_HOME", str(desktop))
    app = OctomateConfig()
    assert app.auth is not None
    assert app.auth.local.enabled is True

    monkeypatch.setenv("OCTOMATE__AUTH__LOCAL__ENABLED", "false")
    overridden = OctomateConfig()
    assert overridden.auth is not None
    assert overridden.auth.local.enabled is False


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.0.2.1", "2001:db8::1"])
def test_local_auth_requires_a_loopback_host(host: str) -> None:
    auth = auth_config()
    OctomateConfig.model_validate({"host": host, "auth": auth})
    auth.local.enabled = True
    with pytest.raises(
        ValidationError, match=r"auth\.local\.enabled requires a loopback"
    ):
        OctomateConfig.model_validate({"host": host, "auth": auth})


def test_oauth_refresh_leeway_loads_from_yaml_and_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOMATE_HOME", str(tmp_path))
    assert OctomateConfig().oauth.token_refresh_leeway == timedelta(minutes=5)
    (tmp_path / "oauth.yaml").write_text("oauth:\n  token_refresh_leeway: 60\n")
    assert OctomateConfig().oauth.token_refresh_leeway == timedelta(seconds=60)
    monkeypatch.setenv("OCTOMATE__OAUTH__TOKEN_REFRESH_LEEWAY", "PT2M")
    assert OctomateConfig().oauth.token_refresh_leeway == timedelta(minutes=2)


def test_oauth_refresh_leeway_rejects_negative_durations() -> None:
    with pytest.raises(ValidationError, match="token_refresh_leeway"):
        OctomateConfig.model_validate({"oauth": {"token_refresh_leeway": -1}})


def test_oauth_authorization_lifetime_loads_from_yaml_and_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOMATE_HOME", str(tmp_path))
    assert OctomateConfig().oauth.authorization_lifetime == timedelta(minutes=10)
    (tmp_path / "oauth.yaml").write_text("oauth:\n  authorization_lifetime: 180\n")
    assert OctomateConfig().oauth.authorization_lifetime == timedelta(minutes=3)
    monkeypatch.setenv("OCTOMATE__OAUTH__AUTHORIZATION_LIFETIME", "PT2M")
    assert OctomateConfig().oauth.authorization_lifetime == timedelta(minutes=2)


@pytest.mark.parametrize("lifetime", [0, -1])
def test_oauth_authorization_lifetime_rejects_nonpositive_durations(
    lifetime: int,
) -> None:
    with pytest.raises(ValidationError, match="authorization_lifetime"):
        OctomateConfig.model_validate({"oauth": {"authorization_lifetime": lifetime}})


@pytest.mark.parametrize(
    "uri",
    [
        "https://user:password@octomate.example",
        "https://octomate.example/path",
        "https://octomate.example?query=1",
        "https://octomate.example#fragment",
    ],
)
def test_shared_authorization_uri_requires_a_public_origin(uri: str) -> None:
    with pytest.raises(ValidationError, match="callback_base_uri"):
        OctomateConfig.model_validate({"oauth": {"callback_base_uri": uri}})


def test_one_vendor_can_be_mounted_once_per_account() -> None:
    # The key is the connector id, so two GitHubs differ by name rather than by
    # anything the config has to invent.
    config = OctomateConfig.model_validate(
        {
            "tentacles": {
                "github_work": configured_mcp(client_id="Iv1.a"),
                "github_home": configured_mcp(client_id="Iv1.b"),
            },
            "oauth": {"encryption_key": "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8="},
        }
    )

    work = config.tentacles["github_work"]
    home = config.tentacles["github_home"]
    assert isinstance(work, OAuthMcpConfig)
    assert isinstance(home, OAuthMcpConfig)
    assert (work.client_id, home.client_id) == ("Iv1.a", "Iv1.b")


def test_an_mcp_block_without_a_type_is_refused() -> None:
    # Nothing else in the block says which tentacle builds it.
    with pytest.raises(ValidationError, match="tag"):
        OctomateConfig.model_validate(
            {"tentacles": {"linear_home": {"client_id": "lin_b"}}}
        )


def slack_channel_block(**overrides: object) -> dict[str, object]:
    return {
        "type": "slack",
        "agents": ["inkling"],
        "app_id": "A-test",
        "bot_token": "xoxb-test",
        "app_token": "xapp-test",
        **overrides,
    }


def test_a_slack_channel_offering_its_tools_needs_the_apps_oauth_client() -> None:
    with pytest.raises(ValidationError, match="needs an `oauth` block"):
        OctomateConfig.model_validate(
            {
                "tentacles": {
                    "inkling": {
                        "type": "inkling",
                        "models": [{"name": "openai:gpt-4o"}],
                    },
                    "slack": slack_channel_block(mcp=True),
                }
            }
        )


def test_a_slack_oauth_client_stores_tokens_and_so_needs_the_key() -> None:
    deployment = {
        "tentacles": {
            "inkling": {"type": "inkling", "models": [{"name": "openai:gpt-4o"}]},
            "slack": slack_channel_block(
                mcp=True, oauth={"client_id": "1.2", "client_secret": "shh"}
            ),
        }
    }

    with pytest.raises(
        ValidationError,
        match=r"oauth\.encryption_key is required when tentacles\.slack\.oauth",
    ):
        OctomateConfig.model_validate(deployment)

    config = OctomateConfig.model_validate(
        {
            **deployment,
            "oauth": {"encryption_key": urlsafe_b64encode(bytes(range(32))).decode()},
        }
    )
    slack = config.tentacles["slack"]
    assert isinstance(slack, SlackChannelConfig)
    assert slack.oauth is not None
    # What the forwarded tools need and nothing that posts as the person.
    assert slack.oauth.scopes == SLACK_MCP_SCOPES
    assert "chat:write" not in slack.oauth.scopes
    assert str(slack.oauth.callback_base_uri) == "http://localhost:8000/"


def test_users_are_not_loaded_from_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOMATE_HOME", str(tmp_path))
    (tmp_path / "users.yaml").write_text("users: [invalid old configuration]\n")

    config = OctomateConfig()

    assert "users.yaml" not in CONFIG_FILES
    assert "users" not in OctomateConfig.model_fields
    assert "users" not in config.model_dump()


@pytest.mark.parametrize("config_type", [ClaudeCodeConfig, CodexConfig, DeepseekConfig])
def test_harness_configs_discover_models(
    config_type: type[ClaudeCodeConfig | CodexConfig | DeepseekConfig],
) -> None:
    config = config_type()
    assert "claims" not in config.model_dump()


@pytest.mark.parametrize("config_type", [ClaudeCodeConfig, CodexConfig, DeepseekConfig])
@pytest.mark.parametrize("models", [None, ["provider:future-model"]])
def test_harness_configs_ignore_obsolete_model_lists(
    config_type: type[ClaudeCodeConfig | CodexConfig | DeepseekConfig],
    models: list[str] | None,
) -> None:
    config = config_type.model_validate({"models": models})
    assert "models" not in config.model_dump()
    assert not hasattr(config, "models")


def test_channel_rejects_obsolete_model_bindings() -> None:
    with pytest.raises(ValidationError, match="Input should be a valid string"):
        ChannelConfig.model_validate(
            {"type": "fake", "agents": [{"agent": "claude", "model": "opus"}]}
        )


def test_runtime_model_names_are_open_and_can_delegate_the_default() -> None:
    assert (
        AgentModelConfig(agent="codex", model="openai:a-future-model").model
        == "openai:a-future-model"
    )
    assert AgentModelConfig(agent="claude", model=None).model is None


@pytest.mark.parametrize("method", ["client_secret_basic", "client_secret_post"])
def test_configured_oauth_requires_its_client_secret(method: str) -> None:
    payload = configured_mcp().model_dump(mode="json")
    payload["flows"][0]["token_endpoint_auth_method"] = method
    with pytest.raises(ValidationError, match="requires client_secret"):
        OAuthMcpConfig.model_validate(payload)
    payload["client_secret"] = "application-secret"
    config = OAuthMcpConfig.model_validate(payload)
    assert "application-secret" not in config.model_dump_json()


def test_configured_oauth_refuses_an_unused_client_secret() -> None:
    payload = configured_mcp().model_dump(mode="json")
    payload["client_secret"] = "application-secret"
    with pytest.raises(ValidationError, match="client_secret requires"):
        OAuthMcpConfig.model_validate(payload)


@pytest.mark.parametrize(
    "url", ["http://auth.example/token", "ftp://auth.example/token"]
)
def test_configured_oauth_requires_https_endpoints(url: str) -> None:
    payload = configured_mcp().model_dump(mode="json")
    payload["flows"][0]["token_endpoint"] = url
    with pytest.raises(ValidationError, match="https"):
        OAuthMcpConfig.model_validate(payload)


@pytest.mark.parametrize("kind", ["oauth", "github"])
def test_authorization_code_mcp_requires_callback_configuration(kind: str) -> None:
    payload = configured_mcp().model_dump(mode="json")
    payload.update(type=kind, url="https://api.githubcopilot.com/mcp")
    payload["flows"] = [
        {
            "type": "authorization_code",
            "authorization_endpoint": "https://auth.example/authorize",
            "token_endpoint": "https://auth.example/token",
        }
    ]
    with pytest.raises(ValidationError, match=r"oauth\.callback_base_uri is required"):
        OctomateConfig.model_validate(
            {
                "tentacles": {"work": payload},
                "oauth": {"encryption_key": "x" * 43 + "="},
            }
        )


@pytest.mark.parametrize("enabled", [None, False, True])
def test_acp_connects_only_when_configured_and_enabled(
    monkeypatch: pytest.MonkeyPatch, enabled: bool | None
) -> None:
    application = importlib.import_module("octomate.app")
    config = OctomateConfig.model_validate(
        {
            "tentacles": {}
            if enabled is None
            else {"bridge": {"type": "acp", "enabled": enabled}}
        }
    )
    monkeypatch.setattr(application, "config", config)
    with patch("logfire.configure"), patch("logging.basicConfig"):
        host = application.create_app()
    host.build_middleware_stack()
    routes = [
        context.path
        for context in iter_route_contexts(host.routes)
        if isinstance(context.original_route, APIWebSocketRoute)
    ]
    if enabled:
        assert isinstance(host.tentacles["bridge"], AcpChannelTentacle)
        assert list(host.tentacles) == ["bridge"]
        assert not host.agents
        assert routes.count("/api/acp") == 1
    else:
        assert list(host.tentacles) == []
        assert "/api/acp" not in routes


@pytest.mark.parametrize("runtime", ["claude", "codex", "deepseek"])
def test_native_tentacles_use_their_type_as_id_and_connect_once(
    monkeypatch: pytest.MonkeyPatch, runtime: str
) -> None:
    application = importlib.import_module("octomate.app")
    config = OctomateConfig.model_validate({"tentacles": {runtime: {"type": runtime}}})
    monkeypatch.setattr(application, "config", config)
    with patch("logfire.configure"), patch("logging.basicConfig"):
        host = application.create_app()
        other = application.create_app()
    agent = host.agents[runtime]
    assert isinstance(agent, ClaudeTentacle | CodexTentacle | DeepseekTentacle)
    assert type(agent).type == runtime
    assert agent.id == agent.type
    routes = list(host.routes)
    with pytest.raises(ValueError, match=f"tentacle '{runtime}' already connected"):
        host.connect(other.agents[runtime])
    assert host.agents == {runtime: agent}
    assert host.routes == routes


def test_connect_rejects_conflicting_tentacle_and_core_routes() -> None:
    class RoutedTentacle(Tentacle):
        def __init__(self, id: str, octomate: Octomate, router: APIRouter) -> None:
            super().__init__(id=id, octomate=octomate)
            self.router = router

        def routers(self) -> tuple[APIRouter, ...]:
            return (self.router,)

    host = Octomate()

    first = APIRouter()

    @first.post("/hooks/shared/{item_id}")
    async def first_http(item_id: str) -> dict[str, str]:
        return {"id": item_id}

    @first.websocket("/hooks/shared/stream")
    async def first_ws() -> None:
        return None

    host.connect(RoutedTentacle("alpha", host, first))

    # Same path with a different HTTP method does not conflict.
    different_method = APIRouter()

    @different_method.get("/hooks/shared/{other_id}")
    async def read_http(other_id: str) -> dict[str, str]:
        return {"id": other_id}

    host.connect(RoutedTentacle("reader", host, different_method))

    # Same HTTP method and matching path pattern fails fast naming both sides.
    http_clash = APIRouter()

    @http_clash.post("/hooks/shared/{different_name}")
    async def clash_http(different_name: str) -> dict[str, str]:
        return {"id": different_name}

    before_routes = list(host.routes)
    with pytest.raises(
        ValueError,
        match=(
            r"Tentacle 'beta' route POST /hooks/shared/\{different_name\} "
            r"conflicts with existing POST /hooks/shared/\{item_id\}"
        ),
    ):
        host.connect(RoutedTentacle("beta", host, http_clash))
    assert "beta" not in host.tentacles
    assert host.routes == before_routes

    # Same WebSocket path fails fast naming both sides.
    ws_clash = APIRouter()

    @ws_clash.websocket("/hooks/shared/stream")
    async def clash_ws() -> None:
        return None

    with pytest.raises(
        ValueError,
        match=(
            r"Tentacle 'gamma' route WS /hooks/shared/stream "
            r"conflicts with existing WS /hooks/shared/stream"
        ),
    ):
        host.connect(RoutedTentacle("gamma", host, ws_clash))
    assert "gamma" not in host.tentacles
    assert host.routes == before_routes

    # Colliding with a built-in route fails fast naming both sides.
    core_clash = APIRouter()

    @core_clash.get("/docs")
    async def clash_docs() -> dict[str, str]:
        return {}

    with pytest.raises(
        ValueError,
        match=r"Tentacle 'delta' route GET /docs conflicts with existing GET /docs",
    ):
        host.connect(RoutedTentacle("delta", host, core_clash))
    assert "delta" not in host.tentacles


@pytest.mark.parametrize("agent_type", ["codex", "claude", "deepseek", "acp_agent"])
@pytest.mark.parametrize("icon_url", [None, "/custom-agent.svg", ""])
def test_agent_icons_keep_runtime_defaults_and_configured_overrides(
    monkeypatch: pytest.MonkeyPatch, agent_type: str, icon_url: str | None
) -> None:
    tentacle_id = "coding" if agent_type == "acp_agent" else agent_type
    application = importlib.import_module("octomate.app")
    config = OctomateConfig.model_validate(
        {
            "tentacles": {
                tentacle_id: {
                    "type": agent_type,
                    "icon_url": icon_url,
                    **(
                        {"provider": {"command": "custom-agent"}}
                        if agent_type == "acp_agent"
                        else {}
                    ),
                }
            }
        }
    )
    monkeypatch.setattr(application, "config", config)
    with patch("logfire.configure"), patch("logging.basicConfig"):
        host = application.create_app()
    defaults = {
        "codex": "/agent-icons/openai.svg",
        "claude": "/agent-icons/claude.svg",
        "deepseek": "/agent-icons/deepseek.svg",
        "acp_agent": None,
    }
    agent = host.agents[tentacle_id]
    expected = defaults[agent_type] if icon_url is None else icon_url
    assert agent.icon_url == (URL(expected) if expected is not None else None)
    assert agent.info(agent.catalog).icon_url == expected
    agent_config = agent.config
    assert agent_config is not None
    for override in [
        "/updated-agent.svg",
        "https://icons.example.com/icon.svg?v=1%2F2#light",
        "",
        None,
    ]:
        agent_config.icon_url = override
        assert agent.info(agent.catalog).icon_url == (
            defaults[agent_type] if override is None else override
        )


@pytest.mark.parametrize("public_api", [False, True])
def test_acp_harnesses_are_independent_of_the_public_api(
    monkeypatch: pytest.MonkeyPatch, public_api: bool
) -> None:
    application = importlib.import_module("octomate.app")
    config = OctomateConfig.model_validate(
        {
            "tentacles": {
                **({"entry": {"type": "acp"}} if public_api else {}),
                "first": {
                    "type": "acp_agent",
                    "provider": {"command": "first-agent", "args": ["--acp"]},
                },
                "second": {
                    "type": "acp_agent",
                    "gateway": False,
                    "provider": {"command": "second-agent"},
                },
                "disabled": {
                    "type": "acp_agent",
                    "enabled": False,
                    "provider": {"command": "unavailable"},
                },
                "console": {"type": "fastapi", "agents": ["first", "second"]},
            }
        }
    )
    monkeypatch.setattr(application, "config", config)
    with patch("logfire.configure"), patch("logging.basicConfig"):
        app = application.create_app()
    assert set(app.agents) == {"first", "second"}
    if public_api:
        assert isinstance(app.tentacles["entry"], AcpChannelTentacle)
    first = app.agents["first"]
    second = app.agents["second"]
    assert isinstance(first, AcpAgentTentacle)
    assert isinstance(second, AcpAgentTentacle)
    assert AcpAgentTentacle.type == "acp"
    assert first.type == second.type == "acp"
    assert first.id == "first"
    assert second.id == "second"
    assert first.config.provider.command == "first-agent"
    assert first.config.provider.args == ["--acp"]
    assert first.info(first.catalog).gateway
    assert not second.info(second.catalog).gateway
    routes = [
        context.path
        for context in iter_route_contexts(app.routes)
        if isinstance(context.original_route, APIWebSocketRoute)
    ]
    assert routes.count("/api/acp") == int(public_api)


def test_acp_agent_requires_a_provider() -> None:
    with pytest.raises(ValidationError, match=r"provider\s+Field required"):
        OctomateConfig.model_validate({"tentacles": {"harness": {"type": "acp_agent"}}})


def test_acp_channel_rejects_an_agent_provider() -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        OctomateConfig.model_validate(
            {
                "tentacles": {
                    "entry": {
                        "type": "acp",
                        "provider": {"command": "agent"},
                    }
                }
            }
        )


def test_channel_cannot_select_acp_api_as_an_agent() -> None:
    with pytest.raises(ValidationError, match="configured agent tentacle"):
        OctomateConfig.model_validate(
            {
                "tentacles": {
                    "entry": {"type": "acp"},
                    "console": {"type": "fastapi", "agents": ["entry"]},
                }
            }
        )


def test_startup_builds_tentacles_by_type_and_keeps_their_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    application = importlib.import_module("octomate.app")
    config = OctomateConfig.model_validate(
        {
            "tentacles": {
                "web": {"type": "fastapi", "agents": ["codex"]},
                "codex": {"type": "codex"},
                "claude": {"type": "claude"},
                "bridge": {"type": "acp"},
                "tools": {"type": "bare", "url": "https://mcp.example/mcp"},
                "github": configured_mcp().model_dump(mode="json")
                | {"type": "github", "url": "https://api.githubcopilot.com/mcp"},
                "linear": {
                    "type": "oauth_discovery",
                    "url": "https://mcp.linear.app/mcp",
                },
                "disabled": {
                    "type": "bare",
                    "url": "https://disabled.example/mcp",
                    "enabled": False,
                },
            },
            "oauth": {
                "encryption_key": "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=",
                "callback_base_uri": "https://octomate.example",
            },
        }
    )
    monkeypatch.setattr(application, "config", config)
    with patch("logfire.configure"), patch("logging.basicConfig"):
        host = application.create_app()
    assert list(host.tentacles) == [
        "web",
        "codex",
        "claude",
        "bridge",
        "tools",
        "github",
        "linear",
    ]
    assert list(host.agents) == ["codex", "claude"]
    assert list(host.channels) == ["web"]
    assert list(host.mcp.tentacles) == ["tools", "github", "linear"]
    assert host.channels["web"].agent_ids == ["codex", "claude"]
    assert isinstance(config.tentacles["linear"], DiscoveredOAuthMcpConfig)
    assert host.mcp.tentacles["linear"].info.auth_kind == "oauth"

    assert isinstance(config.tentacles["github"], GithubConfig)
    assert isinstance(host.mcp.tentacles["github"], GithubTentacle)


@pytest.mark.parametrize("setting", ["encryption_key", "callback_base_uri"])
def test_discovered_oauth_template_requires_authorization_settings(
    setting: str,
) -> None:
    oauth = {
        "encryption_key": "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=",
        "callback_base_uri": "https://octomate.example",
    }
    del oauth[setting]
    template = {"type": "oauth_discovery", "url": "https://mcp.linear.app/mcp"}
    with pytest.raises(ValidationError, match=rf"oauth\.{setting} is required"):
        OctomateConfig.model_validate(
            {"tentacles": {"linear": template}, "oauth": oauth}
        )
    OctomateConfig.model_validate(
        {"tentacles": {"linear": {**template, "enabled": False}}}
    )


@pytest.mark.parametrize("field", ["client_id", "client_secret", "flows"])
def test_discovered_oauth_template_rejects_manual_client_settings(field: str) -> None:
    with pytest.raises(ValidationError, match="extra_forbidden"):
        DiscoveredOAuthMcpConfig.model_validate(
            {"url": "https://mcp.linear.app/mcp", field: "manual setting"}
        )


@pytest.mark.parametrize("duplicate", [False, True])
def test_configured_oauth_rejects_empty_or_duplicate_flows(duplicate: bool) -> None:
    payload = configured_mcp().model_dump(mode="json")
    payload["flows"] = payload["flows"] * 2 if duplicate else []
    with pytest.raises(ValidationError):
        OAuthMcpConfig.model_validate(payload)


def test_the_console_stream_cannot_be_turned_off() -> None:
    """The console reads every reply off its stream, so a channel with it off would
    answer nothing; the config refuses it rather than failing each reply."""
    assert FastapiChannelConfig(agents=["inkling"]).stream.enabled
    with pytest.raises(ValidationError, match=r"stream\.enabled"):
        FastapiChannelConfig.model_validate(
            {"agents": ["inkling"], "stream": {"enabled": False}}
        )


def test_trunkline_config_accepts_only_static_frontend_fields(tmp_path: Path) -> None:
    parsed = OctomateConfig.model_validate(
        {"tentacles": {"ui": {"type": "web", "static_dir": str(tmp_path)}}}
    )
    assert isinstance(parsed.tentacles["ui"], TrunklineConfig)
    with pytest.raises(ValidationError):
        OctomateConfig.model_validate(
            {
                "tentacles": {
                    "ui": {
                        "type": "web",
                        "static_dir": str(tmp_path),
                        "agents": ["codex"],
                    }
                }
            }
        )


@pytest.mark.parametrize(
    "url",
    [
        "https://api.githubcopilot.com.evil.example/mcp",
        "https://api.githubcopilot.com/other",
        "https://api.githubcopilot.com/mcpevil",
        "https://api.githubcopilot.com:8443/mcp",
        "https://user:secret@api.githubcopilot.com/mcp",
        "https://api.githubcopilot.com/mcp?query=1",
        "https://api.githubcopilot.com/mcp#fragment",
    ],
)
def test_github_config_rejects_invalid_provider_endpoints(url: str) -> None:
    payload = configured_mcp().model_dump(mode="json")
    payload.update(type="github", url=url)
    with pytest.raises(ValidationError, match="GitHub MCP URL"):
        GithubConfig.model_validate(payload)


async def test_app_filters_only_stateless_mcp_cleanup(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    application = importlib.import_module("octomate.app")
    monkeypatch.setattr(application, "config", OctomateConfig())
    with patch("logfire.configure"), patch("logging.basicConfig"):
        application.create_app()

    logger = logging.getLogger("mcp.server.streamable_http")
    with caplog.at_level(logging.INFO, logger=logger.name):
        await StreamableHTTPServerTransport(mcp_session_id=None).terminate()
        await StreamableHTTPServerTransport(mcp_session_id="active").terminate()
        logger.warning("Terminating session: None")
    assert [r for r in caplog.record_tuples if r[0] == logger.name] == [
        (logger.name, logging.INFO, "Terminating session: active"),
        (logger.name, logging.WARNING, "Terminating session: None"),
    ]


@pytest.mark.parametrize("accept_context", [False, True])
def test_app_sets_distributed_tracing_policy(
    monkeypatch: pytest.MonkeyPatch, accept_context: bool
) -> None:
    application = importlib.import_module("octomate.app")
    config = OctomateConfig.model_validate(
        {"telemetry": {"distributed_tracing": accept_context}}
    )
    monkeypatch.setattr(application, "config", config)
    with patch("logfire.configure") as configure, patch("logging.basicConfig"):
        application.create_app()
    assert configure.call_args.kwargs["distributed_tracing"] is accept_context


def test_app_configures_logfire_and_otlp_exporters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    application = importlib.import_module("octomate.app")

    logfire_cfg = OctomateConfig.model_validate(
        {
            "telemetry": {
                "exporter": {
                    "type": "logfire",
                    "base_url": "https://logfire-eu.pydantic.dev",
                }
            }
        }
    )
    monkeypatch.setattr(application, "config", logfire_cfg)
    with patch("logfire.configure") as configure, patch("logging.basicConfig"):
        application.create_app()
    assert configure.call_args.kwargs["send_to_logfire"] == "if-token-present"
    assert configure.call_args.kwargs["additional_span_processors"] is None
    assert (
        configure.call_args.kwargs["advanced"].base_url
        == "https://logfire-eu.pydantic.dev"
    )

    otlp_cfg = OctomateConfig.model_validate(
        {
            "telemetry": {
                "exporter": {
                    "type": "otlp",
                    "endpoint": "http://127.0.0.1:4318",
                }
            }
        }
    )
    monkeypatch.setattr(application, "config", otlp_cfg)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    with patch("logfire.configure") as configure, patch("logging.basicConfig"):
        application.create_app()
    assert configure.call_args.kwargs["send_to_logfire"] is False
    processors = configure.call_args.kwargs["additional_span_processors"]
    assert processors is not None
    assert len(processors) == 1
    assert os.environ["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] == (
        "http://127.0.0.1:4318/v1/traces"
    )
