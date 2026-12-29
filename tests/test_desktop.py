import asyncio
import json
import socket
import subprocess
from contextvars import Context
from importlib.machinery import ModuleSpec
from pathlib import Path
from unittest.mock import patch

import httpx2
import pytest
from octomate_protocol.config import config_home
from pydantic import HttpUrl, SecretStr
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine

from desktop.host import DesktopServer, discover_agents, prepare_installation
from octomate import Octomate
from octomate.app import build_tentacle
from octomate.config import (
    AcpAgentConfig,
    ClaudeCodeConfig,
    CodexConfig,
    DeepseekConfig,
    OctomateConfig,
)
from octomate.config.acp import AcpProvider
from octomate.config.agents import AgentConfig
from octomate.config.agents.common import public_host_url
from octomate.config.channels import FastapiChannelConfig
from octomate.config.database import DatabaseSettings, database_settings
from octomate.config.habitat import NativeHabitatConfig
from octomate.config.trunkline import TrunklineConfig
from octomate.habitat import NativeHabitat
from octomate.managers.files import FileManager
from octomate.managers.storages import HostStorageManager
from octomate.schemas.habitat import HabitatScope
from octomate.schemas.thread import ThreadKey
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
    config = OctomateConfig()
    with patch("desktop.host.probe_host_agents", return_value=results) as probe:
        asyncio.run(discover_agents(config, static_dir))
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
        asyncio.run(discover_agents(OctomateConfig(), static_dir))
        probe.assert_not_called()
    assert tentacles.read_text() == manual
    assert (root / ".env").read_bytes() == original
    assert OctomateConfig().port == 9001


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
        probes = await discover_agents(config, tmp_path)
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
            await discover_agents(config, tmp_path)
            assert set(probe.call_args.args[0]) == {"claude"}
        assert ("claude" in config.tentacles) is ready
        assert not config.tentacles["codex"].enabled
        deepseek = config.tentacles["deepseek"]
        assert isinstance(deepseek, DeepseekConfig)
        assert deepseek.native.port == (port or 0)
        assert tentacles.read_text() == original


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
        DesktopServer(app, child, "alice")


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
        server = DesktopServer(app, child, "alice")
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
            server = DesktopServer(app, child, "alice")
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


@pytest.mark.parametrize("setup", ["prompt", "cancel", "reopen", "explicit"])
async def test_desktop_hands_session_only_to_parent(
    in_memory_engine: AsyncEngine, setup: str
) -> None:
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
        server = DesktopServer(app, child, "alice" if setup == "explicit" else None)
        if setup == "reopen":
            await server.auth.local_owner(create_as="alice")
        # The real host starts outside the fixture's active SQLAlchemy materia.
        serving = asyncio.create_task(
            server.serve(sockets=[listener]), context=Context()
        )
        try:
            parent.settimeout(10)
            if setup in {"prompt", "cancel"}:
                prompt = json.loads(await asyncio.to_thread(stream.readline))
                assert prompt == {
                    "chooseUsername": True,
                    "url": f"http://127.0.0.1:{port}",
                }
                assert await server.auth.local_owner() is None
            if setup == "cancel":
                parent.shutdown(socket.SHUT_WR)
                assert await asyncio.to_thread(stream.read) == b""
                assert await server.auth.local_owner() is None
                return
            if setup == "prompt":
                parent.sendall(b'"alice"\n')
            handoff = json.loads(await asyncio.to_thread(stream.read))
            assert handoff["url"] == f"http://127.0.0.1:{port}"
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
