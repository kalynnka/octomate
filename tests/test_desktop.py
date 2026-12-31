import asyncio
import json
import shlex
import socket
import sqlite3
import subprocess
import sys
import tomllib
from contextlib import closing
from contextvars import Context
from importlib.machinery import ModuleSpec
from pathlib import Path
from unittest.mock import patch

import httpx2
import pytest
from alembic import command as alembic_command
from alembic.config import Config
from alembic.script import ScriptDirectory
from octomate_protocol.config import config_home
from pydantic import HttpUrl, SecretStr, TypeAdapter
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine

from desktop.host import (
    ALEMBIC_INI,
    APP_VERSION,
    DesktopDependencyError,
    DesktopServer,
    DesktopUpgradeError,
    HabitatCheck,
    Setup,
    apply_desktop_defaults,
    install_dependencies,
    prepare_installation,
    prepare_launch,
    upgrade_installation,
)
from octomate import Octomate
from octomate.app import build_tentacle
from octomate.config import (
    AcpAgentConfig,
    ClaudeCodeConfig,
    CodexConfig,
    DeepseekConfig,
    DesktopConfig,
    OctomateConfig,
)
from octomate.config.acp import AcpChannelConfig, AcpProvider
from octomate.config.agents import AgentConfig
from octomate.config.agents.common import public_host_url
from octomate.config.channels import FastapiChannelConfig
from octomate.config.database import DatabaseSettings, database_settings
from octomate.config.habitat import (
    NativeHabitatConfig,
    SbxHabitatConfig,
    SrtHabitatConfig,
)
from octomate.config.tentacles import TentacleConfigVariant
from octomate.config.trunkline import TrunklineConfig
from octomate.habitat import NativeHabitat
from octomate.managers.files import FileManager
from octomate.managers.storages import HostStorageManager
from octomate.schemas.habitat import HabitatScope
from octomate.schemas.thread import ThreadKey
from octomate.schemas.user import HabitatPreferences
from octomate.server import Server
from octomate.tentacles.acp.base import AcpAgentTentacle
from octomate.tentacles.fastapi import FastapiTentacle
from octomate.types.providers import AgentProbeResult, HostProvider
from tentacles.codex import CodexTentacle
from tests.agent.acp.test_tentacle import custom_provider as custom_provider
from tests.support.invocations import invocation_for
from tests.support.users import a_user, auth_config


async def test_data_root_is_independent_of_launch_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "app data"
    root.mkdir()
    monkeypatch.setenv("OCTOMATE_DATA_ROOT", str(root))
    monkeypatch.delenv("OCTOMATE_HOME")
    monkeypatch.delenv("OCTOMATE_DB_URL")
    for cwd in (tmp_path, root):
        monkeypatch.chdir(cwd)
        assert config_home() == root / "config"
        assert make_url(DatabaseSettings().db_url).database == str(root / "octomate.db")
        storage = HostStorageManager()
        assert storage.volumes_dir == root / "volumes"
        assert storage.get(tmp_path / "external").path == tmp_path / "external"
    await FileManager().storage.write("attachment", b"contents")
    assert (root / "files" / "attachment").read_bytes() == b"contents"

    monkeypatch.setenv("OCTOMATE_HOME", str(tmp_path / "custom"))
    monkeypatch.setenv("OCTOMATE_DB_URL", "sqlite+aiosqlite:///:memory:")
    assert config_home() == tmp_path / "custom"
    assert DatabaseSettings().db_url == "sqlite+aiosqlite:///:memory:"


@pytest.mark.parametrize(
    "agents",
    [(), ("codex",), ("claude",), ("deepseek",), ("codex", "claude", "deepseek")],
)
def test_prepare_fresh_installation_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agents: tuple[str, ...]
) -> None:
    root = tmp_path / "app data"
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setenv("OCTOMATE_DATA_ROOT", str(root))
    monkeypatch.delenv("OCTOMATE_HOME")
    monkeypatch.delenv("OCTOMATE_DB_URL")
    monkeypatch.delenv("DSH_HOME", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))
    deepseek = DeepseekConfig(host_provider=True)
    deepseek.native.port = 0
    if agents == ("deepseek",):
        monkeypatch.setenv("DSH_HOME", str(tmp_path / "custom-dsh"))
    monkeypatch.setattr(
        OctomateConfig,
        "model_config",
        {**OctomateConfig.model_config, "env_file": ".env"},
    )
    monkeypatch.setattr(database_settings, "db_url", DatabaseSettings().db_url)
    database = root / "octomate.db"
    assert make_url(database_settings.db_url).database == str(database)
    static_dir = tmp_path / "web"
    static_dir.mkdir()
    (static_dir / "index.html").write_text("Octomate")

    results = {
        name: AgentProbeResult("credentials detected", HostProvider(name))
        if name in agents
        else AgentProbeResult("signed out")
        for name in ("codex", "claude", "deepseek")
    }
    prepare_installation(static_dir)
    static_dir = static_dir.rename(tmp_path / "moved web")
    config = OctomateConfig()
    with patch("desktop.host.probe_host_agents", return_value=results) as probe:
        asyncio.run(apply_desktop_defaults(config, static_dir))
        probe.assert_awaited_once()
        assert set(probe.call_args.args[0]) == set(results)
    assert config.auth is not None
    assert config.auth.local.enabled
    assert isinstance(config.habitats["native"], NativeHabitatConfig)
    for name in agents:
        agent = config.tentacles[name]
        assert isinstance(agent, AgentConfig)
        assert agent.host_provider
        assert agent.habitat.name == "native"
        if agents == ("deepseek",):
            assert agent.profile_path == tmp_path / "custom-dsh"
    assert config.tentacles == {
        **({"codex": CodexConfig(host_provider=True)} if "codex" in agents else {}),
        **(
            {"claude": ClaudeCodeConfig(host_provider=True)}
            if "claude" in agents
            else {}
        ),
        **({"deepseek": deepseek} if "deepseek" in agents else {}),
        "trunkline": FastapiChannelConfig(agents=[]),
        "ui": TrunklineConfig(static_dir=static_dir),
        "desktop": DesktopConfig(),
    }
    assert database.stat().st_size > 0
    assert (root / ".env").stat().st_mode & 0o077 == 0
    original = (root / ".env").read_bytes()
    (config_home() / "octomate.yaml").write_text("port: 9001\n")
    tentacles = config_home() / "tentacles.yaml"
    manual = (
        "tentacles:\n"
        "  codex: {type: codex, enabled: false}\n"
        "  custom: {type: acp_agent, provider: {command: my-agent}}\n"
        "  api: {type: fastapi, agents: [custom]}\n"
    )
    tentacles.write_text(manual)
    with patch("desktop.host.probe_host_agents") as probe:
        prepare_installation(static_dir)
        asyncio.run(apply_desktop_defaults(OctomateConfig(), static_dir))
        probe.assert_not_called()
    assert tentacles.read_text() == manual
    assert (root / ".env").read_bytes() == original
    assert OctomateConfig().port == 9001


def test_each_tentacle_has_an_installable_extra() -> None:
    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    extras = project["project"]["optional-dependencies"]
    variants = TypeAdapter(TentacleConfigVariant).json_schema()["discriminator"][
        "mapping"
    ]
    assert set(extras) == {*variants, "all"}
    assert extras["all"] == [f"octomate[{','.join(sorted(variants))}]"]


async def test_desktop_discovers_host_clis_before_installing_sdks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOMATE_DATA_ROOT", str(tmp_path))
    monkeypatch.delenv("OCTOMATE_HOME")
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    auth = auth_config()
    auth.local.enabled = True
    config = OctomateConfig(
        auth=auth, tentacles={"ui": TrunklineConfig(static_dir=tmp_path)}
    )
    for name, output in (
        ("codex", "Logged in using ChatGPT"),
        ("claude", '{"authMethod":"claude.ai","apiProvider":"firstParty"}'),
    ):
        binary = tmp_path / name
        binary.write_text(f"#!/bin/sh\necho '{output}'\n")
        binary.chmod(0o700)
    with (
        patch("octomate.config.agents.codex.find_spec", return_value=None),
        patch("octomate.config.agents.claude.find_spec", return_value=None),
    ):
        await apply_desktop_defaults(config, tmp_path)
    codex = config.tentacles["codex"]
    claude = config.tentacles["claude"]
    assert isinstance(codex, CodexConfig)
    assert codex.executable == tmp_path / "codex"
    assert isinstance(claude, ClaudeCodeConfig)
    assert claude.executable == tmp_path / "claude"
    codex.executable = tmp_path / "override"
    await apply_desktop_defaults(config, tmp_path)
    assert codex.executable == tmp_path / "override"


def test_desktop_installs_only_missing_enabled_dependencies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOMATE_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr("desktop.host.REQUIREMENTS", tmp_path)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    for group in ("acp+acp_agent", "codex", "codex-runtime", "claude"):
        (tmp_path / f"{group}.txt").write_text(group)
    config = OctomateConfig(tentacles={"codex": CodexConfig(enabled=False)})
    installed: list[tuple[str, bool]] = []

    def install(requirements: Path, target: Path, host_claude: bool) -> None:
        installed.append((requirements.stem, host_claude))
        target.mkdir(parents=True)

    monkeypatch.setattr("desktop.host.install_wheels", install)
    install_dependencies(config)
    assert not installed
    config.tentacles["adapter"] = AcpAgentConfig(provider=AcpProvider(command="agent"))
    install_dependencies(config)
    config.tentacles["channel"] = AcpChannelConfig()
    config.tentacles["codex"] = CodexConfig(executable=tmp_path / "codex")
    config.tentacles["claude"] = ClaudeCodeConfig(executable=tmp_path / "claude")
    sender, receiver = socket.socketpair()
    with sender, receiver, receiver.makefile("rb") as stream:
        install_dependencies(config, sender)
        install_dependencies(config, sender)
        sender.shutdown(socket.SHUT_WR)
        assert [json.loads(line) for line in stream] == [
            {"installing": ["claude"]},
            {"installing": ["codex"]},
        ]
    assert installed == [("acp+acp_agent", False), ("claude", True), ("codex", False)]
    config.tentacles["codex"] = CodexConfig()
    config.tentacles["claude"] = ClaudeCodeConfig()
    install_dependencies(config)
    assert installed[3:] == [("claude", False), ("codex-runtime", False)]


def test_desktop_retries_only_the_failed_dependency_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOMATE_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr("desktop.host.REQUIREMENTS", tmp_path)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    for name in ("acp", "claude"):
        (tmp_path / f"{name}.txt").write_text(name)
    config = OctomateConfig(
        tentacles={"adapter": AcpChannelConfig(), "claude": ClaudeCodeConfig()}
    )
    attempts: list[str] = []

    def install(requirements: Path, target: Path, host_claude: bool) -> None:
        attempts.append(requirements.stem)
        if len(attempts) == 2:
            raise subprocess.CalledProcessError(1, "pip")
        target.mkdir(parents=True)

    monkeypatch.setattr("desktop.host.install_wheels", install)
    sender, receiver = socket.socketpair()
    with sender, receiver, receiver.makefile("rb") as stream:
        receiver.sendall(b"retry\n")
        receiver.shutdown(socket.SHUT_WR)
        install_dependencies(config, sender)
        sender.shutdown(socket.SHUT_WR)
        assert [json.loads(line) for line in stream] == [
            {"installing": ["acp"]},
            {"installing": ["claude"]},
            {"installFailed": True},
            {"installing": ["claude"]},
        ]
    assert attempts == ["acp", "claude", "claude"]


def test_desktop_discards_incomplete_installs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOMATE_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr("desktop.host.REQUIREMENTS", tmp_path)
    (tmp_path / "acp.txt").write_text("test")
    config = OctomateConfig(tentacles={"channel": AcpChannelConfig()})
    with (
        patch("subprocess.run", side_effect=subprocess.CalledProcessError(1, "pip")),
        pytest.raises(DesktopDependencyError, match="acp"),
    ):
        install_dependencies(config)
    assert not list((tmp_path / "dependencies").glob("*/*"))


async def test_desktop_probes_each_host_agent_once_until_rescan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOMATE_DATA_ROOT", str(tmp_path))
    monkeypatch.delenv("OCTOMATE_HOME")
    auth = auth_config()
    auth.local.enabled = True
    config = OctomateConfig(
        auth=auth,
        tentacles={
            "ui": TrunklineConfig(static_dir=tmp_path),
            "deepseek": DeepseekConfig(host_provider=True),
            "codex": CodexConfig(enabled=False),
        },
    )
    detected = AgentProbeResult("credentials detected", HostProvider("claude"))
    with (
        patch.object(
            ClaudeCodeConfig, "probe_host_provider", return_value=detected
        ) as claude,
        patch.object(
            DeepseekConfig,
            "probe_host_provider",
            return_value=AgentProbeResult("signed out"),
        ) as deepseek,
        patch.object(CodexConfig, "probe_host_provider") as codex,
    ):
        probes = await apply_desktop_defaults(config, tmp_path)
        app = Octomate(config=config)
        for name, agent in config.tentacles.items():
            if isinstance(agent, AgentConfig) and agent.enabled:
                app.connect(build_tentacle(name, agent, app))
        app.providers.startup_probes = probes
        await app.providers.discover_host_providers(app.agents)
        claude.assert_called_once()
        deepseek.assert_called_once()
        codex.assert_not_called()
        assert app.providers.host_providers == {"claude": "octomate-claude"}

        claude.return_value = AgentProbeResult("signed out")
        await app.providers.discover_host_providers(app.agents)
        assert claude.call_count == 2
        assert not app.providers.host_providers


@pytest.mark.parametrize("port", [None, 3081, 9012])
async def test_desktop_rediscovers_missing_agents_without_overriding_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, port: int | None
) -> None:
    monkeypatch.setenv("OCTOMATE_DATA_ROOT", str(tmp_path))
    monkeypatch.delenv("OCTOMATE_HOME")
    home = tmp_path / "config"
    home.mkdir()
    tentacles = home / "tentacles.yaml"
    original = (
        "tentacles:\n"
        f"  ui: {{type: web, static_dir: '{tmp_path}'}}\n"
        "  codex: {type: codex, enabled: false}\n"
        "  deepseek:\n"
        "    type: deepseek\n"
        "    host_provider: true\n"
    )
    if port is not None:
        original += f"    native: {{port: {port}}}\n"
    tentacles.write_text(original)
    auth = auth_config()
    auth.local.enabled = True
    for ready in (False, True):
        config = OctomateConfig(auth=auth)
        result = (
            AgentProbeResult("credentials detected", HostProvider("claude"))
            if ready
            else AgentProbeResult("signed out")
        )
        with patch(
            "desktop.host.probe_host_agents", return_value={"claude": result}
        ) as probe:
            await apply_desktop_defaults(config, tmp_path)
            assert set(probe.call_args.args[0]) == {"claude"}
        assert ("claude" in config.tentacles) is ready
        assert not config.tentacles["codex"].enabled
        deepseek = config.tentacles["deepseek"]
        assert isinstance(deepseek, DeepseekConfig)
        assert deepseek.native.port == (port or 0)
        assert tentacles.read_text() == original


async def test_desktop_leaves_custom_web_root_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOMATE_DATA_ROOT", str(tmp_path))
    monkeypatch.delenv("OCTOMATE_HOME")
    ui = TrunklineConfig(static_dir=tmp_path / "custom")
    auth = auth_config()
    auth.local.enabled = True
    config = OctomateConfig(auth=auth, tentacles={"ui": ui})
    with patch("desktop.host.probe_host_agents") as probe:
        await apply_desktop_defaults(config, tmp_path / "bundle")
        probe.assert_not_called()
    assert ui.static_dir == tmp_path / "custom"


def test_setup_does_not_adopt_an_existing_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOMATE_DATA_ROOT", str(tmp_path))
    monkeypatch.delenv("OCTOMATE_HOME")
    database = tmp_path / "octomate.db"
    database.write_bytes(b"existing installation")
    prepare_installation(tmp_path)
    assert database.read_bytes() == b"existing installation"
    assert not config_home().exists()
    assert not (tmp_path / ".env").exists()


@pytest.fixture
def installed_desktop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> OctomateConfig:
    monkeypatch.setenv("OCTOMATE_DATA_ROOT", str(tmp_path))
    monkeypatch.delenv("OCTOMATE_HOME", raising=False)
    config_home().mkdir()
    (tmp_path / ".env").touch()
    database = tmp_path / "octomate.db"
    url = f"sqlite+aiosqlite:///{database}"
    monkeypatch.setenv("OCTOMATE_DB_URL", url)
    monkeypatch.setattr(database_settings, "db_url", url)
    assert make_url(database_settings.db_url).database == str(database)
    auth = auth_config()
    auth.local.enabled = True
    return OctomateConfig(auth=auth)


def test_desktop_upgrades_once_and_preserves_wal(
    installed_desktop: OctomateConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alembic = Config(str(ALEMBIC_INI))
    head = ScriptDirectory.from_config(alembic).get_current_head()
    assert head
    alembic_command.upgrade(alembic, "b12e450477a9")
    with closing(sqlite3.connect(tmp_path / "octomate.db")) as source:
        source.execute("PRAGMA journal_mode=WAL")
        source.execute("CREATE TABLE pending (value TEXT)")
        source.execute("INSERT INTO pending VALUES ('saved')")
        source.commit()
        upgrade_installation(installed_desktop)
        assert source.execute("SELECT version_num FROM alembic_version").fetchall() == [
            (head,)
        ]
        source.execute("SELECT preferences FROM users")
        source.execute("SELECT model FROM conversations")
        assert source.execute("SELECT value FROM pending").fetchall() == [("saved",)]

    with patch("desktop.host.command.upgrade") as upgrade:
        upgrade_installation(installed_desktop)
        marker = tmp_path / "schema-head"
        marker.write_text(head + "\n")
        monkeypatch.setattr("desktop.host.PACKAGED_HEAD", marker)
        with patch("desktop.host.ScriptDirectory.from_config") as scripts:
            upgrade_installation(installed_desktop)
            scripts.assert_not_called()
        upgrade.assert_not_called()
    assert not (tmp_path / "backups").exists()


def test_desktop_refuses_unknown_revision_and_skips_external_database(
    installed_desktop: OctomateConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(sqlite3.connect(tmp_path / "octomate.db")) as source:
        source.execute("CREATE TABLE alembic_version (version_num TEXT)")
        source.execute("INSERT INTO alembic_version VALUES ('future')")
        source.commit()
    with pytest.raises(DesktopUpgradeError, match="not supported"):
        upgrade_installation(installed_desktop)
    monkeypatch.setattr(
        database_settings, "db_url", f"sqlite+aiosqlite:///{tmp_path}/other.db"
    )
    with patch("desktop.host.sqlite3.connect") as connect:
        upgrade_installation(installed_desktop)
        connect.assert_not_called()
    assert not (tmp_path / "backups").exists()


def test_desktop_rolls_back_the_entire_failed_upgrade(
    installed_desktop: OctomateConfig, tmp_path: Path
) -> None:
    alembic_command.upgrade(Config(str(ALEMBIC_INI)), "b12e450477a9")
    database = tmp_path / "octomate.db"
    with closing(sqlite3.connect(database)) as source:
        source.execute("PRAGMA journal_mode=WAL")
        # Fail after the preferences and model columns have both been added.
        source.execute("""
            CREATE TRIGGER fail_upgrade BEFORE UPDATE ON alembic_version
            WHEN NEW.version_num = 'df21aea705b6'
            BEGIN SELECT RAISE(ABORT, 'injected migration failure'); END
        """)
        source.commit()
    with pytest.raises(DesktopUpgradeError, match="upgrade failed") as error:
        upgrade_installation(installed_desktop)
    assert "injected migration failure" in str(error.value.__cause__)
    assert "injected migration failure" not in str(error.value)
    with closing(sqlite3.connect(database)) as source:
        assert source.execute("SELECT version_num FROM alembic_version").fetchall() == [
            ("b12e450477a9",)
        ]
        assert "preferences" not in {
            row[1] for row in source.execute("PRAGMA table_info(users)")
        }
        assert "model" not in {
            row[1] for row in source.execute("PRAGMA table_info(conversations)")
        }
    assert not (tmp_path / "backups").exists()


def test_host_profiles_default_to_cli_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    for key in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "DSH_HOME"):
        monkeypatch.delenv(key, raising=False)
    assert CodexConfig().profile_path == tmp_path / ".codex"
    assert ClaudeCodeConfig().profile_path == tmp_path / ".claude"
    assert DeepseekConfig().profile_path == tmp_path / ".dsh"
    assert AgentConfig(type="custom").profile_path is None


@pytest.mark.parametrize("directory", ["~/custom", "custom"])
def test_host_profile_is_normalized_at_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, directory: str
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    agent = CodexConfig.model_validate({"host_profile": directory})
    assert agent.host_profile == tmp_path / "custom"


@pytest.mark.parametrize("override", [False, True])
def test_agent_status_uses_custom_homes_and_discards_cli_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    override: bool,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    codex = CodexConfig(host_profile=Path("~/custom-codex") if override else None)
    claude = ClaudeCodeConfig(
        host_profile=Path("~/custom-claude") if override else None
    )
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.setenv(
        "CODEX_HOME", str(tmp_path / ("wrong" if override else "custom-codex"))
    )
    monkeypatch.setenv(
        "CLAUDE_CONFIG_DIR", str(tmp_path / ("wrong" if override else "custom-claude"))
    )
    (tmp_path / "custom-codex").mkdir()
    (tmp_path / "custom-claude").mkdir()
    for name, command, variable, output in (
        ("bin/codex", "login status", "CODEX_HOME", "Logged in using ChatGPT"),
        (
            "_bundled/claude",
            "auth status",
            "CLAUDE_CONFIG_DIR",
            '{"authMethod":"oauth_token","apiProvider":"firstParty","email":"private-output"}',
        ),
    ):
        binary = tmp_path / name
        binary.parent.mkdir()
        binary.write_text(
            f'#!/bin/sh\n[ "$*" = "{command}" ] || exit 2\n'
            f'test -d "${variable}" || exit 1\n'
            f"echo private-output >&2\necho '{output}'\n"
            'test -f "$0.signed-in"\n'
        )
        binary.chmod(0o700)
    package = ModuleSpec("fixture", None, origin=str(tmp_path / "__init__.py"))
    with (
        patch("octomate.config.agents.codex.find_spec", return_value=package),
        patch("octomate.config.agents.claude.find_spec", return_value=package),
    ):
        (tmp_path / "bin/codex.signed-in").touch()
        assert codex.probe_host_provider().provider == HostProvider(
            "codex", "openai-responses", "oauth"
        )
        assert claude.probe_host_provider().status == "signed out"
        (tmp_path / "_bundled/claude.signed-in").touch()
        (tmp_path / "custom-claude/settings.json").write_text(
            '{"env":{"ANTHROPIC_BASE_URL":"https://user:private-key@proxy.example/v1?token=private-output#private"}}'
        )
        assert claude.probe_host_provider().provider == HostProvider(
            "claude", "anthropic-messages", "oauth", HttpUrl("https://proxy.example/v1")
        )
        assert (
            AgentConfig(type="custom", host_provider=True).probe_host_provider().status
            == "unavailable"
        )
    captured = capfd.readouterr()
    assert "private-output" not in captured.out + captured.err


@pytest.mark.parametrize(
    "url", ["https://example.com/private-token", "file:///v1", "https://[invalid"]
)
def test_private_or_invalid_host_endpoint_is_omitted(url: str) -> None:
    assert public_host_url(url) is None


def test_dsh_discovery_requires_a_runtime_and_provider_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("DSH_HOME", str(tmp_path))
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    agent = DeepseekConfig()
    assert agent.probe_host_provider().status == "unavailable"
    dsh = tmp_path / "dsh"
    dsh.write_text('#!/bin/sh\necho private-output\n[ "$1" = "--version" ]\n')
    dsh.chmod(0o700)
    assert agent.probe_host_provider().status == "unconfigured"
    store = tmp_path / ".credentials.yaml"
    store.write_text("version: 1\nrefs: {MCP_TOKEN: other}\n")
    assert agent.probe_host_provider().status == "unconfigured"
    store.write_text("version: 1\nrefs: {DEEPSEEK_API_KEY: private-key}\n")
    assert agent.probe_host_provider().provider == HostProvider("deepseek")
    monkeypatch.setenv("DSH_HOME", str(tmp_path / "wrong"))
    assert DeepseekConfig(
        host_profile=tmp_path
    ).probe_host_provider().provider == HostProvider("deepseek")
    monkeypatch.setenv("DSH_HOME", str(tmp_path))
    store.write_text("refs: [")
    assert agent.probe_host_provider().status == "check failed"
    store.unlink()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "private-key")
    assert agent.probe_host_provider().provider == HostProvider("deepseek")
    captured = capfd.readouterr()
    assert "private" not in captured.out + captured.err


def test_discovery_skips_missing_and_broken_runtimes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "missing"))
    with patch("octomate.config.agents.codex.find_spec", return_value=None):
        assert CodexConfig().probe_host_provider().status == "unavailable"
    package = ModuleSpec("fixture", None, origin=str(tmp_path / "__init__.py"))
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/codex").touch(mode=0o700)
    with (
        patch("octomate.config.agents.codex.find_spec", return_value=package),
        patch("octomate.config.agents.common.subprocess.run") as run,
    ):
        assert CodexConfig().probe_host_provider().status == "unconfigured"
        run.assert_not_called()
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        run.side_effect = subprocess.TimeoutExpired("codex", 5)
        assert CodexConfig().probe_host_provider().status == "check failed"


def test_desktop_requires_local_auth() -> None:
    app = Octomate(config=OctomateConfig(auth=auth_config()))
    parent, child = socket.socketpair()
    with parent, child, pytest.raises(ValueError, match=r"auth\.local\.enabled"):
        DesktopServer(app, child, Setup(username="alice"))


@pytest.mark.parametrize("claude_detected", [False, True])
async def test_desktop_grants_only_the_local_owner_native_host_profiles(
    in_memory_engine: AsyncEngine, tmp_path: Path, claude_detected: bool
) -> None:
    auth = auth_config()
    auth.local.enabled = True
    profiles = {
        name: tmp_path / f"custom-{name}" for name in ("codex", "claude", "deepseek")
    }
    config = OctomateConfig.model_validate(
        {
            "auth": auth,
            "providers": [{"type": "openai", "name": "team", "api_key": "test"}],
            "tentacles": {
                name: {"type": name, "host_provider": True, "host_profile": str(path)}
                for name, path in profiles.items()
            },
        }
    )
    app = Octomate(config=config)
    for name, agent_config in config.tentacles.items():
        profiles[name].mkdir()
        app.connect(build_tentacle(name, agent_config, app))
    results = {
        name: AgentProbeResult("credentials detected", HostProvider(name))
        for name in app.agents
    }
    if not claude_detected:
        results["claude"] = AgentProbeResult("signed out")
        del profiles["claude"]
    with patch("octomate.providers.probe_host_agents", return_value=results):
        await app.providers.discover_host_providers(app.agents)
    parent, child = socket.socketpair()
    with parent, child, patch.object(Server, "startup"):
        server = DesktopServer(app, child, Setup(username="alice"))
        owner = await server.auth.local_owner(create_as="alice")
        assert owner is not None
        habitat = (
            app.habitats.pool("native")
            .residence(HabitatScope(user_id=owner.id))
            .habitat
        )
        assert isinstance(habitat, NativeHabitat)
        assert not habitat.host_profiles
        await server.startup()
    assert habitat.host_profiles == profiles
    other = await a_user("bob")
    for name, user, named, shared in (
        ("codex", owner, False, True),
        ("codex", other, False, False),
        ("codex", owner, True, False),
        ("deepseek", owner, False, True),
        ("deepseek", other, False, False),
        ("claude", owner, False, claude_detected),
        ("claude", other, False, False),
    ):
        agent = app.agents[name]
        thread = await app.threads.ensure(
            ThreadKey(
                channel_tentacle_id="trunkline", chat_type="dm", chat_id=user.username
            ),
            owner_id=user.id,
        )
        async with app.invocations.invoke(
            agent,
            thread=thread,
            conversation=await app.conversations.ensure(
                thread.id, agent_tentacle_id=agent.id
            ),
            owner_id=user.id,
            preferences=await app.invocations.resolve(
                agent,
                user.id,
                overrides={agent.id: {"provider": "team"}} if named else None,
            ),
        ) as invocation:
            assert isinstance(invocation.habitat, NativeHabitat)
            assert invocation.habitat.host_profiles == (
                {name: profiles[name]} if shared else {}
            )
            assert invocation.home is not None
            assert invocation.environment["HOME"] == str(invocation.home)
            assert habitat.mounts["home"] is not None
            assert habitat.host_profiles == profiles
            if shared and isinstance(agent, CodexTentacle):
                client = await agent.ink.pool.acquire(
                    invocation.habitat,
                    home=invocation.home,
                    env={**invocation.environment, "CODEX_HOME": str(profiles[name])},
                )
                assert client is agent.ink.pool.core_client
                assert agent.ink.shared_home
                assert (agent.ink.pool.config.env or {})["CODEX_HOME"] == str(
                    profiles[name]
                )
    profile = await app.volumes.get(owner.id, usage="native")
    assert profile is not None
    async with (
        profile(),
        app.habitats.pool("native").acquire(
            profile, owner_id=owner.id, mode="native"
        ) as unscoped,
    ):
        assert isinstance(unscoped, NativeHabitat)
        assert unscoped.host_profiles == {}
    async with (
        profile(),
        app.habitats.pool("native").acquire(
            profile, owner_id=owner.id, mode="native", agent_id="deepseek"
        ) as scoped,
    ):
        assert isinstance(scoped, NativeHabitat)
        assert scoped.host_profiles == {"deepseek": profiles["deepseek"]}
    await app.habitats.close()


@pytest.mark.parametrize("granted", [False, True])
@pytest.mark.parametrize("dedicated", [False, True])
async def test_acp_only_uses_the_granted_agent_profile_for_native_turns(
    custom_provider: AcpProvider,
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    granted: bool,
    dedicated: bool,
) -> None:
    home = tmp_path / "local-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    custom_provider.env["ACP_TEST_IDENTITY"] = SecretStr("0")
    profile = tmp_path / "custom-profile"
    if dedicated:
        config = AcpAgentConfig(
            provider=custom_provider,
            host_provider=True,
            host_profile=profile,
            host_profile_env="MY_AGENT_DIR",
        )
    else:
        config = AcpAgentConfig(provider=custom_provider, host_provider=True)
    auth = auth_config()
    auth.local.enabled = True
    app = Octomate(config=OctomateConfig(auth=auth))
    agent = app.connect(
        AcpAgentTentacle("custom", app, config=config, deps=app.managers)
    )
    log = tmp_path / "custom-requests.jsonl"
    async with agent:
        discovery = json.loads(log.read_text().splitlines()[0])
        assert discovery["home"] == str(home)
        assert discovery["custom_home"] == (str(profile) if dedicated else None)
        parent, child = socket.socketpair()
        with parent, child, patch.object(Server, "startup"):
            server = DesktopServer(app, child, Setup(username="alice"))
            await server.startup()
        owner = await server.auth.local_owner()
        assert owner is not None
        user = owner if granted else await a_user("bob")
        sender = await app.users.link_verified_profile(agent.id, user.username, user)
        thread = await app.threads.ensure(
            ThreadKey(
                channel_tentacle_id=agent.id, chat_type="dm", chat_id=user.username
            ),
            owner_id=user.id,
        )
        address = thread.key.address(sender.channel_user_id)
        for method in ("session/new", "session/load"):
            async with invocation_for(
                agent,
                conversation_address=address,
                thread_id=thread.id,
                owner_id=user.id,
            ) as invocation:
                await agent.run(
                    "hello",
                    conversation_address=address,
                    invocation=invocation,
                    interactive=False,
                )
                records = [json.loads(line) for line in log.read_text().splitlines()]
                assert method in {row["message"].get("method") for row in records}
                launch = records[0]
                assert invocation.home is not None
                assert invocation.home != home
                assert launch["home"] == str(
                    home if granted and not dedicated else invocation.home
                )
                assert launch["custom_home"] == (
                    str(profile) if granted and dedicated else None
                )
    assert "MY_AGENT_DIR" not in custom_provider.env
    assert "HOME" not in custom_provider.env
    await app.habitats.close()


@pytest.mark.parametrize(
    "selected", [[], ["claude"], ["claude", "codex"], ["deepseek"]]
)
async def test_desktop_selects_agents_before_installation(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    selected: list[str],
) -> None:
    monkeypatch.setenv("OCTOMATE_DATA_ROOT", str(tmp_path))
    monkeypatch.delenv("OCTOMATE_HOME")
    home = config_home()
    home.mkdir()
    path = home / "tentacles.yaml"
    original = "tentacles:\n  ui: {type: web, static_dir: '@desktop'}\n"
    path.write_text(original)
    auth = auth_config()
    auth.local.enabled = True
    config = OctomateConfig(auth=auth)
    parent, child = socket.socketpair()

    async def discover(agents: dict[str, AgentConfig]) -> dict[str, AgentProbeResult]:
        parent.setblocking(False)
        assert json.loads(parent.recv(1024)) == {"chooseUsername": True}
        parent.sendall(
            json.dumps(
                {"username": "alice", "agents": selected, "history": "7"}
            ).encode()
            + b"\n"
        )
        return {
            name: AgentProbeResult("signed out")
            if name == "deepseek"
            else AgentProbeResult("credentials detected", HostProvider(name))
            for name in agents
        }

    with (
        parent,
        child,
        patch("desktop.host.probe_host_agents", side_effect=discover),
        patch("desktop.host.shutil.which", return_value=None),
        patch("desktop.host.discover_reh_dir", return_value=tmp_path / "Mac's runtime"),
    ):
        if "deepseek" in selected:
            with pytest.raises(ValueError, match="selection"):
                await prepare_launch(config, tmp_path, child, None)
            assert path.read_text() == original
            return
        setup, probes = await prepare_launch(config, tmp_path, child, None)
        assert setup == Setup(username="alice", agents=set(selected), history="7")
        review = json.loads(parent.recv(4096))
        command = shlex.split(review["habitats"]["srt"].pop("command"))
        assert command == [
            sys.executable,
            "-I",
            "-B",
            "-m",
            "octomate_cli.main",
            "habitat",
            "setup",
            "srt",
            "--install",
            "--reh-dir",
            str(tmp_path / "Mac's runtime"),
        ]
        assert review == {
            "habitats": {
                "srt": {
                    "installed": False,
                    "ready": False,
                    "configured": False,
                    "modes": ["workspace", "hosted"],
                },
                "sbx": {
                    "installed": False,
                    "ready": False,
                    "configured": False,
                    "modes": ["workspace", "hosted"],
                },
            },
            "agentModes": {"codex": "workspace", "claude": "hosted"},
            "agents": {
                "codex": "credentials detected",
                "claude": "credentials detected",
                "deepseek": "signed out",
            },
        }
    assert set(config.tentacles) == {"ui", "desktop", *selected}
    assert set(probes) == {"deepseek", *selected}
    reopened = OctomateConfig(auth=auth)
    assert reopened.tentacles["ui"] == TrunklineConfig(static_dir=Path("@desktop"))
    for name in {"codex", "claude"} - set(selected):
        agent = reopened.tentacles[name]
        assert isinstance(agent, AgentConfig)
        assert not agent.enabled
        assert agent.host_provider
    assert set(selected).isdisjoint(reopened.tentacles)
    assert "deepseek" not in reopened.tentacles
    if len(selected) == 2:
        assert path.read_text() == original


async def test_desktop_checks_habitat_before_saving_workspace(
    in_memory_engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOMATE_DATA_ROOT", str(tmp_path))
    monkeypatch.delenv("OCTOMATE_HOME")
    home = config_home()
    home.mkdir()
    image = "sandbox@sha256:" + "b" * 64
    (home / "octomate.yaml").write_text(
        f"port: 9012\nhabitats:\n  native: {{type: native}}\n  sbx: {{type: sbx, image: '{image}'}}\n"
    )
    auth = auth_config()
    auth.local.enabled = True
    config = OctomateConfig(auth=auth)
    config.tentacles.update(
        codex=CodexConfig(), claude=ClaudeCodeConfig(), deepseek=DeepseekConfig()
    )
    parent, child = socket.socketpair()
    probes = {
        name: AgentProbeResult("credentials detected", HostProvider(name))
        for name in ("claude", "codex", "deepseek")
    }
    with (
        parent,
        child,
        parent.makefile("rb") as stream,
        patch("desktop.host.apply_desktop_defaults", return_value=probes),
        patch(
            "desktop.host.discover_reh_dir", side_effect=[None, None, None, tmp_path]
        ),
        patch("desktop.host.parse_reh_version", return_value=(1, 143, 17232)),
        patch("desktop.host.shutil.which", return_value="/usr/local/bin/tool"),
        patch("desktop.host.check_habitat") as check,
    ):
        parent.sendall(
            b'{"check":"srt"}\nskip\n{"check":"srt"}\n'
            b'{"username":"alice","agents":["codex","claude","deepseek"],'
            b'"habitats":["srt","sbx"],"isolation":{'
            b'"codex":{"name":"srt","mode":"workspace"},'
            b'"claude":{"name":"srt","mode":"hosted"},'
            b'"deepseek":{"name":"sbx","mode":"workspace"}}}\n'
        )
        setup, _ = await prepare_launch(config, tmp_path, child, None)
        assert json.loads(stream.readline())["chooseUsername"]
        review = json.loads(stream.readline())
        command = shlex.split(review["habitats"]["srt"].pop("command"))
        assert command[-4:] == ["habitat", "setup", "srt", "--install"]
        assert review["habitats"] == {
            "srt": {
                "installed": True,
                "ready": False,
                "configured": False,
                "modes": ["workspace", "hosted"],
            },
            "sbx": {
                "installed": True,
                "ready": True,
                "configured": True,
                "modes": ["hosted", "workspace"],
            },
        }
        assert json.loads(stream.readline())["count"] == [1, 2]
        assert "error" in json.loads(stream.readline())
        assert json.loads(stream.readline())["count"] == [1, 2]
        assert json.loads(stream.readline())["count"] == [2, 2]
        assert json.loads(stream.readline()) == {"checked": "srt"}
        assert check.call_count == 2
        assert check.call_args_list[0].args == ("sbx",)
        check.assert_called_with("srt", check=True, reh_dir=tmp_path)
        reopened = OctomateConfig(auth=auth)
        assert reopened.port == 9012
        assert reopened.habitats == config.habitats
        assert reopened.habitats["srt"] == SrtHabitatConfig(reh_dir=tmp_path)
        assert reopened.habitats["sbx"] == SbxHabitatConfig(image=image)
        app = Octomate(config=config)
        for name, agent in config.tentacles.items():
            app.connect(build_tentacle(name, agent, app))
        for name, mode in review["agentModes"].items():
            assert mode in app.agents[name].habitable
        with (
            patch.object(Server, "startup"),
            patch.object(DesktopServer, "upgrade_bundle"),
        ):
            server = DesktopServer(app, child, setup)
            await server.startup()
            owner = await server.auth.local_owner()
            assert owner is not None
            saved = await app.users.saved_preferences(owner.id)
            assert saved["agents"] == {
                "codex": {"habitat": HabitatPreferences(name="srt", mode="workspace")},
                "claude": {"habitat": HabitatPreferences(name="srt", mode="hosted")},
                "deepseek": {
                    "habitat": HabitatPreferences(name="sbx", mode="workspace")
                },
            }
        await app.habitats.close()


async def test_desktop_discovers_ready_habitats_without_installing(
    in_memory_engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOMATE_DATA_ROOT", str(tmp_path))
    monkeypatch.delenv("OCTOMATE_HOME")
    config_home().mkdir()
    auth = auth_config()
    auth.local.enabled = True
    config = OctomateConfig(auth=auth)
    config.habitats = {"native": NativeHabitatConfig()}
    digest = "sha256:" + "c" * 64
    parent, child = socket.socketpair()
    with (
        parent,
        child,
        parent.makefile("rb") as stream,
        patch("desktop.host.apply_desktop_defaults", return_value={}),
        patch("desktop.host.shutil.which", return_value="/usr/local/bin/tool"),
        patch("desktop.host.discover_reh_dir", return_value=tmp_path),
        patch("desktop.host.parse_reh_version", return_value=(1, 143, 17232)),
        patch("desktop.host.check_habitat") as check,
        patch("desktop.host.platform.machine", return_value="arm64"),
        patch("desktop.host.subprocess.run") as inspect,
        patch("desktop.host.subprocess.Popen") as build,
    ):
        inspect.return_value.returncode = 0
        inspect.return_value.stdout = f"linux/arm64 octomate-sandbox@{digest}\n"
        parent.sendall(b'{"username":"alice","habitats":["sbx"]}\n')
        await prepare_launch(config, tmp_path, child, None)
        assert json.loads(stream.readline()) == {"chooseUsername": True}
        choices = json.loads(stream.readline())["habitats"]
        assert choices["srt"]["ready"]
        assert choices["sbx"]["ready"]
        assert check.call_count == 2
        inspect.assert_called_once()
        assert inspect.call_args.args[0][:3] == ["docker", "image", "inspect"]
        build.assert_not_called()
        assert "srt" not in config.habitats
        assert config.habitats["sbx"] == SbxHabitatConfig(
            image=f"octomate-sandbox:{APP_VERSION}@{digest}"
        )


async def test_app_sbx_discovery_requires_a_usable_local_image() -> None:
    configured = SbxHabitatConfig(image="octomate-sandbox:0.0.0@sha256:" + "a" * 64)
    with (
        patch("desktop.host.shutil.which", return_value="/usr/local/bin/tool"),
        patch("desktop.host.check_habitat"),
        patch("desktop.host.platform.machine", return_value="arm64"),
        patch("desktop.host.subprocess.run") as inspect,
        patch("desktop.host.subprocess.Popen") as build,
    ):
        inspect.return_value.returncode = 0
        inspect.return_value.stdout = "linux/amd64 octomate-sandbox@sha256:" + "a" * 64
        assert await HabitatCheck(check="sbx").discover(None) is None
        inspect.return_value.returncode = 1
        assert await HabitatCheck(check="sbx").discover(configured) is None
        build.assert_not_called()


def test_app_sbx_setup_reuses_configured_image() -> None:
    configured = SbxHabitatConfig(image="sandbox@sha256:" + "a" * 64)
    parent, child = socket.socketpair()
    with parent, child, patch("desktop.host.check_habitat") as check:
        assert HabitatCheck(check="sbx").prepare(child, configured) is configured
        check.assert_called_once_with("sbx", check=True)
        assert json.loads(parent.recv(1024))["count"] == [1, 1]


def test_app_sbx_setup_stops_before_build_if_docker_is_offline() -> None:
    parent, child = socket.socketpair()
    with (
        parent,
        child,
        patch("desktop.host.check_habitat"),
        patch("desktop.host.shutil.which", return_value="docker"),
        patch("desktop.host.subprocess.run") as run,
    ):
        run.return_value.returncode = 1
        with pytest.raises(ValueError, match="Start the Docker engine"):
            HabitatCheck(check="sbx").prepare(child)
        assert [args.args[0][1] for args in run.call_args_list] == ["image", "info"]


@pytest.mark.parametrize("skip", [False, True])
def test_app_sbx_build_pins_manifest_digest(tmp_path: Path, skip: bool) -> None:
    digest = "sha256:" + "b" * 64
    parent, child = socket.socketpair()
    with (
        parent,
        child,
        patch("desktop.host.check_habitat") as check,
        patch("desktop.host.shutil.which", return_value="docker"),
        patch("desktop.host.TemporaryDirectory") as directory,
        patch("desktop.host.subprocess.run") as engine,
        patch("desktop.host.subprocess.Popen") as build,
    ):
        directory.return_value.__enter__.return_value = tmp_path
        (tmp_path / "image.json").write_text(
            json.dumps({"containerimage.digest": digest})
        )
        engine.return_value.returncode = 0
        engine.return_value.stdout = ""
        process = build.return_value.__enter__.return_value
        process.returncode = 0
        output = tmp_path / "build.log"
        output.write_text(
            "#5 [stage-2  7/16] RUN uv sync --locked\n"
            "#5 1.1 private output\n"
            "#6 [stage-2 10/16] COPY private files\n"
            "#7 exporting to image\n"
        )
        with output.open() as process.stdout:
            if skip:
                parent.sendall(b"skip\n")
                with pytest.raises(ValueError, match="skipped"):
                    HabitatCheck(check="sbx").prepare(child)
                process.terminate.assert_called_once()
                return
            sbx = HabitatCheck(check="sbx").prepare(child)
        child.shutdown(socket.SHUT_WR)
        with parent.makefile("rb") as stream:
            events = [json.loads(line) for line in stream]
        assert [event["count"] for event in events] == [[1, 4], [2, 4]] + [
            [3, 4]
        ] * 4 + [[4, 4]]
        assert "7/16 · Installing Python packages" in events[3]["detail"]
        assert "private" not in json.dumps(events)
        check.assert_called_once_with("sbx", check=True)
        assert "images/sandbox/Dockerfile" in build.call_args.args[0]
        assert isinstance(sbx, SbxHabitatConfig)
        assert sbx.image.endswith("@" + digest)


@pytest.mark.parametrize("choice", [None, "cancel-restart", "skip", "all"])
async def test_rediscover_reviews_opt_outs_without_changing_owner_or_manual_agents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, choice: str | None
) -> None:
    monkeypatch.setenv("OCTOMATE_DATA_ROOT", str(tmp_path))
    monkeypatch.delenv("OCTOMATE_HOME")
    config_home().mkdir()
    path = config_home() / "tentacles.yaml"
    original = (
        "tentacles:\n  ui: {type: web, static_dir: '@desktop'}\n"
        "  codex: {type: codex, host_provider: true, enabled: false}\n"
        "  deepseek: {type: deepseek, enabled: false}\n"
    )
    path.write_text(original)
    auth = auth_config()
    auth.local.enabled = True
    config = OctomateConfig(auth=auth)
    manual = config.tentacles["deepseek"].model_copy(deep=True)
    parent, child = socket.socketpair()
    results = {
        name: AgentProbeResult("credentials detected", HostProvider(name))
        for name in ("codex", "claude")
    }
    with (
        parent,
        child,
        patch("desktop.host.probe_host_agents", return_value=results) as probe,
        patch("desktop.host.install_dependencies") as install,
    ):
        history = None if choice == "skip" else "all"
        if choice is not None:
            parent.sendall(
                Setup(agents={"codex"}, history=history).model_dump_json().encode()
                + b"\n"
            )
        if choice in (None, "cancel-restart"):
            parent.shutdown(socket.SHUT_WR)
            with pytest.raises(SystemExit):
                await prepare_launch(config, tmp_path, child, None, rediscover=True)
            assert install.called is (choice == "cancel-restart")
            assert path.read_text() == original
            return
        pending = asyncio.create_task(
            prepare_launch(config, tmp_path, child, None, rediscover=True)
        )
        with parent.makefile("rb") as responses:
            review = json.loads(await asyncio.to_thread(responses.readline))
            assert json.loads(await asyncio.to_thread(responses.readline)) == {
                "readyToRestart": True
            }
        install.assert_called_once_with(config, child)
        assert path.read_text() == original
        parent.sendall(b"restart\n")
        setup, probes = await pending
        assert set(probe.call_args.args[0]) == {"codex", "claude"}
        assert review == {
            "agents": {
                "codex": "credentials detected",
                "claude": "credentials detected",
            },
            "disabled": ["codex"],
        }
    assert setup == Setup(agents={"codex"}, history=history)
    assert set(probes) == {"codex"}
    reopened = OctomateConfig(auth=auth)
    assert "codex" not in reopened.tentacles
    assert not reopened.tentacles["claude"].enabled
    assert reopened.tentacles["deepseek"] == manual


async def test_desktop_installs_the_octomate_pack_only_once(
    in_memory_engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOMATE_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr("desktop.host.APP_VERSION", "0.1.0")
    auth = auth_config()
    auth.local.enabled = True
    config = OctomateConfig(auth=auth)
    setup = Setup(username="alice")
    app = Octomate(config=config)
    parent, child = socket.socketpair()
    with parent, child, patch.object(Server, "startup"):
        server = DesktopServer(app, child, setup)
        await server.startup()
    owner = await server.auth.local_owner()
    assert owner is not None

    reopened = Octomate(config=config)
    [pack] = await reopened.skills.list_packs(owner.id)
    assert pack.name == "Octomate"
    directory = Path(__file__).parents[1] / "desktop/skills/octomate"
    members = {skill.manifest.frontmatter.name: skill.id for skill in pack.skills}
    assert members.keys() == {
        "setup-habitat",
        "connect-agent",
        "configure-provider",
        "diagnose-environment",
    }
    for name, skill_id in members.items():
        content = await reopened.skills.read(owner.id, skill_id, "SKILL.md")
        assert content == (directory / name / "SKILL.md").read_bytes()

    monkeypatch.setattr("desktop.host.APP_VERSION", "0.2.0")
    parent, child = socket.socketpair()
    with parent, child, patch.object(Server, "startup"):
        await DesktopServer(reopened, child, None).startup()
    [current] = await reopened.skills.list_packs(owner.id)
    assert current.id == pack.id
    assert {skill.id for skill in current.skills} == set(members.values())

    await reopened.skills.delete_pack(owner.id, pack.id)
    for version in ("0.2.0", "0.3.0"):
        monkeypatch.setattr("desktop.host.APP_VERSION", version)
        parent, child = socket.socketpair()
        with parent, child, patch.object(Server, "startup"):
            await DesktopServer(reopened, child, setup).startup()
        assert await reopened.skills.list_packs(owner.id) == []


async def test_desktop_updates_changed_skill_files_on_bundle_upgrade(
    in_memory_engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOMATE_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr("desktop.host.APP_VERSION", "0.2.0-rc.1")
    auth = auth_config()
    auth.local.enabled = True
    app = Octomate(config=OctomateConfig(auth=auth))
    assert app.auth is not None
    owner = await app.auth.local_owner(create_as="alice")
    assert owner is not None
    directory = tmp_path / "skills"
    monkeypatch.setattr("desktop.host.BUNDLED_SKILLS", directory)
    skill = directory / "setup-habitat"
    skill.mkdir(parents=True)
    entry = b"---\nname: setup-habitat\ndescription: Choose a habitat.\n---\n"
    (skill / "SKILL.md").write_bytes(entry)
    guide = skill / "guide.md"
    guide.write_bytes(b"old")
    personal = await app.skills.install_files(
        owner.id, {"SKILL.md": entry.decode()}, "utf-8"
    )

    parent, child = socket.socketpair()
    with parent, child, patch.object(Server, "startup"):
        server = DesktopServer(app, child, None)
        await server.upgrade_bundle(owner.id, first_setup=True)
        [_, original] = await app.skills.list_packs(owner.id)
        guide.write_bytes(b"new")
        with patch.object(app.skills, "list_packs") as listing:
            await server.upgrade_bundle(owner.id, first_setup=False)
            monkeypatch.setattr("desktop.host.APP_VERSION", "0.1.0")
            await server.upgrade_bundle(owner.id, first_setup=False)
            listing.assert_not_called()

        monkeypatch.setattr("desktop.host.APP_VERSION", "0.2.0-rc.2")
        with patch.object(
            app.skills, "install_pack", side_effect=OSError("upload failed")
        ):
            with pytest.raises(OSError, match="upload failed"):
                await server.upgrade_bundle(owner.id, first_setup=False)
        assert (tmp_path / "app-version").read_text() == "0.2.0-rc.1"
        assert (
            await app.skills.read(owner.id, original.skills[0].id, "guide.md") == b"old"
        )
        await server.startup()

    assert (tmp_path / "app-version").read_text() == "0.2.0-rc.2"
    [untouched, updated] = await app.skills.list_packs(owner.id)
    assert untouched.id == personal.id
    assert updated.id != original.id
    assert await app.skills.read(owner.id, updated.skills[0].id, "guide.md") == b"new"


@pytest.mark.parametrize("setup", ["prompt", "cancel", "reopen", "explicit"])
async def test_desktop_hands_session_only_to_parent(
    in_memory_engine: AsyncEngine,
    setup: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OCTOMATE_DATA_ROOT", str(tmp_path))
    auth = auth_config()
    auth.local.enabled = True
    parent, child = socket.socketpair()
    with parent, child, parent.makefile("rb") as stream, socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        app = Octomate(config=OctomateConfig(auth=auth, port=port))
        app.connect(
            FastapiTentacle(
                "trunkline",
                app,
                config=FastapiChannelConfig(agents=[]),
                managers=app.managers,
            )
        )
        assert app.auth is not None
        if setup == "reopen":
            await app.auth.local_owner(create_as="alice")
        parent.settimeout(10)
        if setup == "prompt":
            parent.sendall(b'{"username":"alice"}\n')
        if setup == "cancel":
            parent.shutdown(socket.SHUT_WR)
            with pytest.raises(SystemExit):
                await prepare_launch(app.config, Path("web"), child, None)
            assert await app.auth.local_owner() is None
            return
        setup_data, _ = await prepare_launch(
            app.config, Path("web"), child, "alice" if setup == "explicit" else None
        )
        if setup == "prompt":
            assert json.loads(stream.readline()) == {"chooseUsername": True}
            assert json.loads(stream.readline()) == {"agents": {}}
            assert await app.auth.local_owner() is None
        server = DesktopServer(app, child, setup_data)
        # The real host starts outside the fixture's active SQLAlchemy materia.
        serving = asyncio.create_task(
            server.serve(sockets=[listener]), context=Context()
        )
        try:
            handoff = json.loads(await asyncio.to_thread(stream.read))
            assert handoff["url"] == f"http://127.0.0.1:{port}"
            assert handoff["configHome"] == str(config_home().resolve())
            cookies = handoff["cookies"]
            assert {(c["name"], c["path"]) for c in cookies} == {
                ("octomate_access", "/api"),
                ("octomate_access", "/oauth"),
                ("octomate_refresh", "/api"),
            }
            jar = httpx2.Cookies()
            for cookie in cookies:
                assert cookie["url"] == handoff["url"]
                assert cookie["httpOnly"]
                assert cookie["sameSite"] == "strict"
                jar.set(cookie["name"], cookie["value"], path=cookie["path"])
            async with httpx2.AsyncClient(
                base_url=handoff["url"], trust_env=False
            ) as client:
                assert (await client.get("/api/auth/me")).status_code == 401
                client.cookies.update(jar)
                assert (await client.get("/api/auth/me")).json()["username"] == "alice"
                assert (await client.get("/api/agents/routes")).json() == []
                packs = (await client.get("/api/skills/packs")).json()
                assert [pack["name"] for pack in packs] == (
                    [] if setup == "reopen" else ["Octomate"]
                )
                sent = await client.post(
                    "/api/threads/test/messages",
                    json={"text": "hello"},
                    headers={"X-Octomate-Request": "1"},
                )
                assert sent.status_code == 422
                assert "Configure an agent" in sent.json()["detail"]
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, timeout=10)
