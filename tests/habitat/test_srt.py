"""SRT policy and ownership checks without installing or launching a runtime."""

import asyncio
import importlib
import json
import shutil
import signal
from contextlib import AsyncExitStack
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock, Mock, patch

import anyio
import pytest
from claude_agent_sdk import ClaudeAgentOptions
from pydantic import HttpUrl, SecretStr, ValidationError
from pydantic_ai.workspaces import CommandResult
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import AcpAgentConfig, CodexConfig, OctomateConfig
from octomate.config.acp import AcpProvider
from octomate.config.habitat import SrtHabitatConfig
from octomate.habitat import Habitat, HabitatError
from octomate.habitat.base import ProxidCredential
from octomate.habitat.reh.client import RehClient
from octomate.habitat.srt import SrtHabitat
from octomate.schemas.habitat import HabitatScope, InvocationScope
from octomate.schemas.volumes import Volume
from octomate.schemas.volumes.storage import HostDirectory
from tentacles.claude.transport import workspace as claude_workspace
from tests.support.users import a_user


@pytest.mark.parametrize("gone", [False, True])
async def test_reap_retries_after_waiting_for_exited_leader(
    habitat: SrtHabitat, monkeypatch: pytest.MonkeyPatch, gone: bool
) -> None:
    process = Mock(spec=asyncio.subprocess.Process, pid=123)
    process.wait = AsyncMock(return_value=0)
    habitat.processes.add(process)
    killpg = Mock(
        side_effect=[
            PermissionError("unreaped"),
            ProcessLookupError() if gone else None,
            ProcessLookupError(),
        ]
    )
    monkeypatch.setattr("octomate.habitat.srt.base.os.killpg", killpg)

    await habitat.reap(process)

    assert not habitat.processes
    process.wait.assert_awaited()
    assert [call.args for call in killpg.call_args_list] == [
        (123, signal.SIGTERM),
        (123, signal.SIGTERM),
        (123, signal.SIGKILL),
    ]


async def test_reap_preserves_permission_failure_after_leader_exit(
    habitat: SrtHabitat, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = Mock(spec=asyncio.subprocess.Process, pid=123)
    process.wait = AsyncMock(return_value=0)
    habitat.processes.add(process)
    failure = PermissionError("denied")
    monkeypatch.setattr(
        "octomate.habitat.srt.base.os.killpg", Mock(side_effect=failure)
    )

    with pytest.raises(PermissionError) as caught:
        await habitat.reap(process)

    assert caught.value is failure
    assert process in habitat.processes


async def test_reap_preserves_permission_failure_for_live_leader(
    habitat: SrtHabitat, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = Mock(spec=asyncio.subprocess.Process, pid=123)
    process.wait = AsyncMock(side_effect=anyio.sleep_forever)
    habitat.processes.add(process)
    failure = PermissionError("denied")
    killpg = Mock(side_effect=failure)
    monkeypatch.setattr("octomate.habitat.srt.base.os.killpg", killpg)

    with pytest.raises(PermissionError) as caught:
        await habitat.reap(process)

    assert caught.value is failure
    killpg.assert_called_once_with(123, signal.SIGTERM)
    assert process in habitat.processes


@pytest.mark.parametrize(
    "domain",
    [
        "example.com",
        "api.example.com:443",
        "example.com:80",
        "*.example.com",
        "*.example.com:8443",
        "localhost",
        "localhost:8000",
        "127.0.0.1:8000",
        "[::1]",
        "[::1]:8000",
        "[::ffff:127.0.0.1]:65535",
        "xn--bcher-kva.example",
        "API.example.com",
    ],
)
def test_valid_srt_domains_round_trip(domain: str) -> None:
    config = SrtHabitatConfig(reh_dir=Path("/runtime"), denied_domains=[domain])
    assert config.denied_domains == [domain]
    assert SrtHabitatConfig.model_validate_json(config.model_dump_json()) == config


@pytest.mark.parametrize(
    "domain",
    [
        "",
        "*",
        "*.com",
        "api.*.com",
        "example",
        "https://example.com",
        "example.com/path",
        "example.com?query",
        "user@example.com",
        " example.com",
        "example.com\n",
        "bad_name.example",
        "-bad.example",
        "bad-.example",
        "a..example",
        ".example.com",
        "example.com.",
        "*.127.0.0.1",
        "*.localhost",
        "*.[::1]",
        "999.1.2.3",
        "127.1",
        "0x7f.0.0.1",
        "::1",
        "[not-an-ip]",
        "[::1]suffix",
        "[::1%en0]",
        "example.com:0",
        "example.com:65536",
        "example.com:0443",
        "example.com:-1",
        "example.com:abc",
        "example.com:443.evil.com",
        "[::1]:0",
        "bücher.example",
        "a" * 64 + ".example",
        ".".join(["a" * 63] * 4),
    ],
)
def test_invalid_srt_domains_are_rejected(domain: str) -> None:
    with pytest.raises(ValidationError):
        SrtHabitatConfig(reh_dir=Path("/runtime"), denied_domains=[domain])


def test_srt_domains_reject_non_strings() -> None:
    with pytest.raises(ValidationError):
        SrtHabitatConfig.model_validate(
            {"reh_dir": "/runtime", "denied_domains": [123]}
        )


@pytest.fixture
def habitat(tmp_path: Path) -> SrtHabitat:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "index.js").write_text("")
    executable = runtime / "cli.js"
    executable.touch(mode=0o755)
    reh = tmp_path / "reh"
    reh.mkdir()
    (reh / "node").touch(mode=0o755)
    return SrtHabitat(
        mode="workspace",
        config=SrtHabitatConfig(executable=str(executable), reh_dir=reh),
        user_id=uuid7(),
        host_path=tmp_path / "owner",
    )


@pytest.mark.parametrize("read_only", [False, True])
@pytest.mark.parametrize("denied_domains", [[], ["blocked.example:443"]])
async def test_policy_denies_other_storage_and_host_environment(
    habitat: SrtHabitat,
    monkeypatch: pytest.MonkeyPatch,
    denied_domains: list[str],
    read_only: bool,
) -> None:
    habitat.config = habitat.config.model_copy(
        update={"denied_domains": denied_domains}
    )
    habitat.read_only = read_only
    monkeypatch.setenv("OPERATOR_SECRET", "not-for-guests")
    habitat.configure(habitat.config.executable)
    try:
        assert habitat.settings is not None
        policy = json.loads((Path(habitat.settings.name) / "settings.json").read_text())
        assert policy["filesystem"]["denyRead"] == ["/"]
        writable = (
            [habitat.environment[key] for key in ("HOME", "TMPDIR")]
            if read_only
            else [str(habitat.host_path)]
        )
        settings = Path(await anyio.Path(habitat.settings.name).resolve())
        writable.append(str(settings / "reh"))
        assert policy["filesystem"]["allowWrite"] == [
            {"path": path, "literal": True} for path in writable
        ]
        assert policy["network"]["allowLocalBinding"] is False
        assert policy["network"]["allowedDomains"] == []
        assert policy["network"]["deniedDomains"] == denied_domains
        assert policy["network"]["strictAllowlist"] is False
        assert "OPERATOR_SECRET" not in habitat.environment
        assert Path(habitat.environment["HOME"]).is_relative_to(habitat.host_path)
        assert Path(habitat.environment["TMPDIR"]).is_relative_to(habitat.host_path)
        assert not settings.is_relative_to(habitat.host_path)
    finally:
        await habitat.stop()
    assert not await anyio.Path(settings).exists()


def test_volume_owner_and_resolved_path_are_checked(
    habitat: SrtHabitat, tmp_path: Path
) -> None:
    habitat.host_path.mkdir()
    volume = Volume(owner_id=habitat.user_id, storage=HostDirectory(habitat.host_path))
    assert str(habitat.path(volume)) == str(habitat.host_path)
    with pytest.raises(HabitatError, match="owner"):
        habitat.path(volume.model_copy(update={"owner_id": uuid7()}))
    link = habitat.host_path / "escape"
    link.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(HabitatError, match="owner"):
        habitat.path(Volume(owner_id=habitat.user_id, storage=HostDirectory(link)))


async def test_prepare_checks_platform_and_executable(
    habitat: SrtHabitat, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("octomate.habitat.srt.base.platform.system", lambda: "Linux")
    with pytest.raises(HabitatError, match="macOS only"):
        await habitat.prepare()
    monkeypatch.setattr("octomate.habitat.srt.base.platform.system", lambda: "Darwin")
    with monkeypatch.context() as missing:
        missing.setattr("octomate.habitat.srt.base.shutil.which", lambda _: None)
        with pytest.raises(HabitatError, match="Install SRT"):
            await habitat.prepare()
    assert habitat.settings is None
    monkeypatch.setenv("PATH", "")
    try:
        await habitat.prepare()
        assert habitat.command_prefix()[0] == str(habitat.reh_directory / "node")
        assert habitat.settings is not None
        settings = habitat.settings
        volume = Volume(
            owner_id=habitat.user_id, storage=HostDirectory(habitat.host_path / "new")
        )
        run = AsyncMock(return_value=CommandResult(stdout="", stderr="", exit_code=0))
        monkeypatch.setattr(habitat, "run", run)
        await habitat.prepare(volume)
        assert habitat.settings is settings
        run.assert_awaited_once()
    finally:
        await habitat.stop()


def test_srt_requires_executable_bundled_node(habitat: SrtHabitat) -> None:
    (habitat.config.reh_dir / "node").chmod(0o644)
    with pytest.raises(HabitatError, match="executable Node"):
        habitat.configure(habitat.config.executable)
    assert habitat.settings is None


def test_srt_rejects_bundled_node_linked_into_owner_storage(
    habitat: SrtHabitat,
) -> None:
    habitat.host_path.mkdir()
    node = habitat.config.reh_dir / "node"
    target = node.rename(habitat.host_path / "node")
    node.symlink_to(target)
    with pytest.raises(HabitatError, match="outside owner-writable"):
        habitat.configure(habitat.config.executable)
    assert habitat.settings is None


async def test_resident_rejects_unprepared_and_external_cwd(
    habitat: SrtHabitat, tmp_path: Path
) -> None:
    with pytest.raises(HabitatError, match="Prepare"):
        async with habitat.resident("true", workdir=str(tmp_path)):
            pytest.fail("Unprepared habitat was entered")
    habitat.configure(habitat.config.executable)
    try:
        with pytest.raises(HabitatError, match="working directory"):
            async with habitat.resident("true", workdir=str(tmp_path)):
                pytest.fail("External directory was accepted")
    finally:
        await habitat.stop()


async def test_srt_proxy_injects_only_the_assigned_https_request(
    tmp_path: Path,
) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the SRT launcher")
    (tmp_path / "package.json").write_text('{"type":"module"}')
    (tmp_path / "index.js").write_text(
        """
        import assert from 'node:assert/strict';
        export const SandboxRuntimeConfigSchema = { parse: policy => policy };
        export const SandboxManager = {
          async initialize({ network }) {
            assert.ok(network.tlsTerminate && network.requireHostMatch);
            const send = (url, token, method = 'POST') => network.filterRequest(
              new Request(url, { method, headers: { authorization: 'Bearer ' + token } })
            );
            const endpoint = 'https://test.example/v1/responses';
            const token = process.argv[3].split(' ').at(-1);
            assert.ok(!JSON.stringify([process.argv, process.env]).includes('synthetic-private-key'));
            assert.deepEqual(send(endpoint, token), {
              action: 'allow', setHeaders: [['Authorization', 'Bearer synthetic-private-key']]
            });
            assert.deepEqual(send(endpoint, 'other'), { action: 'allow' });
            const messages = 'https://test.example/v1/messages';
            const claude = url => network.filterRequest(
              new Request(url, { method: 'POST', headers: { 'x-api-key': token } })
            );
            assert.deepEqual(claude(messages + '?beta=true'), {
              action: 'allow', setHeaders: [['x-api-key', 'synthetic-private-key']]
            });
            assert.equal(claude(messages.replace('test.', 'other.')).action, 'deny');
            assert.equal(claude(messages + '/other').action, 'deny');
            assert.equal(send(endpoint, token, 'GET').action, 'deny');
            assert.equal(send(endpoint + '/other', token).action, 'deny');
            assert.equal(send(endpoint.replace('https:', 'http:'), token).action, 'deny');
            assert.equal(send(endpoint.replace('test.', 'other.'), token).action, 'deny');
          },
          wrapWithSandbox() { return '/bin/cat'; },
          reset() {},
        };
        """
    )
    habitat = SrtHabitat(
        mode="hosted",
        config=SrtHabitatConfig(reh_dir=Path(node).parent),
        user_id=uuid7(),
        host_path=tmp_path / "owner",
    )
    credential = ProxidCredential(
        endpoints=(
            HttpUrl("https://test.example/v1/responses"),
            HttpUrl("https://test.example/v1/messages"),
        ),
        key=SecretStr("synthetic-private-key"),
    )
    habitat.configure(str(tmp_path / "cli.js"))
    try:
        async with habitat.resident(
            credential.placeholder,
            workdir=str(habitat.host_path),
            credential=credential,
        ) as stream:
            await stream.send(b"first RPC\n")
            assert await stream.receive() == b"first RPC\n"
    finally:
        await habitat.stop()


async def test_run_rejects_external_cwd_before_connecting(
    habitat: SrtHabitat, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rpc = AsyncMock()
    monkeypatch.setattr(habitat, "rpc", rpc)
    with pytest.raises(HabitatError, match="working directory"):
        await habitat.run(["true"], workdir=str(tmp_path))
    rpc.assert_not_awaited()


async def test_resident_accepts_granted_state_cwd(
    habitat: SrtHabitat, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = (tmp_path / "state").resolve()
    state.mkdir()
    habitat.state_paths = (state,)
    habitat.configure(habitat.config.executable)
    client = Mock(spec=RehClient)
    client.connect.return_value = AsyncMock()
    monkeypatch.setattr(habitat, "rpc", AsyncMock(return_value=client))
    try:
        async with habitat.resident("true", workdir=str(state)):
            pass
        client.connect.assert_called_once()
        assert client.connect.call_args.kwargs["workdir"] == str(state)
    finally:
        await habitat.stop()


@pytest.mark.parametrize("read_only", [False, True])
async def test_workspace_scope_owns_policy_and_disposable_lifetime(
    habitat: SrtHabitat, monkeypatch: pytest.MonkeyPatch, read_only: bool
) -> None:
    monkeypatch.setattr("octomate.habitat.srt.base.platform.system", lambda: "Darwin")
    workspace = habitat.host_path / "work"
    additional = habitat.host_path / "second"
    additional.mkdir(parents=True)
    state = habitat.host_path / "home" / "harness"
    workspace.mkdir(parents=True)
    state.mkdir(parents=True)
    (state / "history").write_text("retained")
    settings: Path | None = None
    temporary: Path | None = None
    # Check unwinding after inspecting the live scope and raising from its body.
    with pytest.raises(RuntimeError, match="turn failed"):  # noqa: PT012
        async with habitat.scope(
            workspace,
            read_only=read_only,
            additional_dirs=(additional,),
            read_paths=(Path("/trusted-runtime"),),
            state_paths=(state,),
        ) as scoped:
            assert isinstance(scoped, SrtHabitat)
            assert scoped.settings is not None
            settings = Path(scoped.settings.name)
            temporary = Path(scoped.environment["HOME"]).parent
            policy = json.loads((settings / "settings.json").read_text())
            writable = [entry["path"] for entry in policy["filesystem"]["allowWrite"]]
            assert (str(workspace) in writable) is not read_only
            assert (str(additional) in writable) is not read_only
            assert str(state) in writable
            assert json.loads(scoped.command_prefix()[-1])["additional_dirs"] == [
                str(additional)
            ]
            assert str(habitat.host_path) not in writable
            assert scoped.config is habitat.config
            assert "/trusted-runtime" in [
                entry["path"] for entry in policy["filesystem"]["allowRead"]
            ]
            assert not habitat.read_paths
            assert not habitat.config.read_paths
            assert habitat.settings is None
            raise RuntimeError("turn failed")
    assert settings is not None
    assert temporary is not None
    assert not await anyio.Path(settings).exists()
    assert not await anyio.Path(temporary).exists()
    assert await anyio.Path(state / "history").read_text() == "retained"


async def test_overlapping_scopes_share_configuration_and_own_their_runtime(
    habitat: SrtHabitat, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("octomate.habitat.srt.base.platform.system", lambda: "Darwin")
    work = habitat.host_path / "work"
    work.mkdir(parents=True)
    habitat.protected_paths = frozenset({PurePosixPath(".agent/token")})
    await habitat.prepare()
    try:
        async with habitat.scope(work) as first:
            assert first.config is habitat.config
            assert first.protected_paths is habitat.protected_paths
            assert first.reh is not habitat.reh
            assert first.resources is not habitat.resources
            assert first.processes is not habitat.processes
            assert first.settings is not habitat.settings
            habitat.mounts["working"][uuid7()] = PurePosixPath(work)
            async with habitat.scope(
                work, read_only=True, required_credentials=habitat.protected_paths
            ) as second:
                assert second.reh is not first.reh
                assert second.scratch != first.scratch
                assert not second.protected_paths
                assert not first.mounts["working"]
                assert second.mounts["working"] == habitat.mounts["working"]
            assert second.reh.closed
            assert second.settings is None
            assert not first.reh.closed
            assert first.settings is not None
        assert first.reh.closed
        assert first.settings is None
        assert not habitat.reh.closed
        assert habitat.settings is not None
    finally:
        await habitat.stop()


@pytest.mark.parametrize("read_only", [False, True])
async def test_workspace_scope_includes_only_selected_project_volumes(
    habitat: SrtHabitat,
    monkeypatch: pytest.MonkeyPatch,
    read_only: bool,
) -> None:
    monkeypatch.setattr("octomate.habitat.srt.base.platform.system", lambda: "Darwin")
    source = habitat.host_path / "source"
    workspace = source / ".worktrees" / str(uuid7())
    unrelated = habitat.host_path / "unrelated"
    workspace.mkdir(parents=True)
    unrelated.mkdir()
    habitat.mounts["working"] = {
        uuid7(): PurePosixPath(source),
        uuid7(): PurePosixPath(unrelated),
    }
    async with habitat.scope(workspace, read_only=read_only) as scoped:
        assert scoped.settings is not None
        policy = json.loads((Path(scoped.settings.name) / "settings.json").read_text())
        readable = [entry["path"] for entry in policy["filesystem"]["allowRead"]]
        writable = [entry["path"] for entry in policy["filesystem"]["allowWrite"]]
        assert str(source) in readable
        assert (str(source) in writable) is not read_only
        assert str(unrelated) not in readable
        assert str(unrelated) not in writable


async def test_workspace_scope_retains_mounted_home_and_cache(
    habitat: SrtHabitat,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("octomate.habitat.srt.base.platform.system", lambda: "Darwin")
    workspace = habitat.host_path / "projects/work"
    workspace.mkdir(parents=True)
    home, environments = habitat.host_path / "home", habitat.host_path / "environments"
    habitat.mounts.update(
        home=PurePosixPath(home), environments=PurePosixPath(environments)
    )
    home.mkdir()
    environments.mkdir()
    attachments = habitat.host_path / "attachments"
    thread_attachments = attachments / str(uuid7())
    thread_attachments.mkdir(parents=True)
    habitat.mounts["attachments"] = PurePosixPath(attachments)
    async with habitat.scope(
        workspace, additional_dirs=(thread_attachments,)
    ) as scoped:
        assert scoped.environment["HOME"] == str(habitat.mounts["home"])
        assert scoped.environment["OCTOMATE_ENVIRONMENTS_DIR"] == str(
            habitat.mounts["environments"]
        )
        assert scoped.environment["UV_CACHE_DIR"] == str(environments / "uv")
        assert scoped.environment["TMPDIR"] != habitat.environment["TMPDIR"]
        assert isinstance(scoped, SrtHabitat)
        assert scoped.settings is not None
        policy = json.loads((Path(scoped.settings.name) / "settings.json").read_text())
        writable = [entry["path"] for entry in policy["filesystem"]["allowWrite"]]
        assert str(habitat.mounts["home"]) in writable
        assert str(habitat.mounts["environments"]) in writable
        assert str(thread_attachments) in writable
        assert str(attachments) not in writable
        assert str(habitat.host_path) not in writable
    assert home.is_dir()
    assert environments.is_dir()


@pytest.mark.parametrize("connection", [False, True])
async def test_srt_reloads_retained_paths_only_when_idle(
    habitat: SrtHabitat, monkeypatch: pytest.MonkeyPatch, connection: bool
) -> None:
    monkeypatch.setattr("octomate.habitat.srt.base.platform.system", lambda: "Darwin")
    app = Octomate(config=OctomateConfig(habitats={"native": habitat.config}))
    app.volumes.host_storage.root = habitat.host_path
    manager = app.habitats["native"]
    scope = (
        HabitatScope(user_id=habitat.user_id)
        if connection
        else InvocationScope(user_id=habitat.user_id, conversation_id=uuid7())
    )
    owner = manager.residence(scope).habitat
    assert isinstance(owner, SrtHabitat)
    home = Volume(
        owner_id=scope.user_id,
        usage="srt",
        storage=HostDirectory(owner.host_home),
        protected_paths=[".old/token"],
    )
    monkeypatch.setattr(
        owner,
        "run",
        AsyncMock(
            return_value=CommandResult(
                stdout=str(owner.path(home)), stderr="", exit_code=0
            )
        ),
    )
    try:
        async with manager.enter(scope, uuid7(), home):
            settings = owner.settings
            assert settings is not None
            assert owner.protected_paths == {PurePosixPath(".old/token")}
            home.protected_paths = [".old/token", ".new/token"]
            with pytest.raises(HabitatError, match="protections changed"):
                async with manager.enter(scope, uuid7(), home):
                    pytest.fail("Admitted with stale protections")
            assert owner.settings is settings
        async with manager.enter(scope, uuid7(), home):
            assert owner.settings is not settings
            settings = owner.settings
            assert settings is not None
            policy = json.loads((Path(settings.name) / "settings.json").read_text())
            for rule in ("denyRead", "denyWrite"):
                assert {
                    entry["path"]
                    for entry in policy["filesystem"][rule]
                    if isinstance(entry, dict)
                } == {str(owner.path(home) / path) for path in home.protected_paths}
        async with manager.enter(scope, uuid7(), home):
            assert owner.settings is settings
    finally:
        await manager.close()
        await app.http_client.aclose()


@pytest.mark.parametrize("path", ["", ".", "/outside", "../token", "dir/../token"])
def test_protected_paths_must_stay_in_the_managed_home(path: str) -> None:
    with pytest.raises(ValidationError, match="relative to the agent home"):
        CodexConfig.model_validate({"protected_paths": [path]})


@pytest.mark.parametrize("paths", [[], [".custom/token"]])
def test_protected_paths_replace_the_harness_defaults(paths: list[str]) -> None:
    config = CodexConfig.model_validate({"protected_paths": paths})
    assert config.protected_paths == tuple(paths)


@pytest.mark.parametrize("command", ["codex-acp", "/opt/bin/claude-agent-acp"])
def test_acp_does_not_infer_protected_paths_from_the_command(command: str) -> None:
    assert not AcpAgentConfig(provider=AcpProvider(command=command)).protected_paths


async def test_agent_protected_paths_cover_shared_home_across_scopes(
    habitat: SrtHabitat, monkeypatch: pytest.MonkeyPatch, in_memory_engine: AsyncEngine
) -> None:
    application = importlib.import_module("octomate.app")
    config = OctomateConfig.model_validate(
        {
            "habitats": {"native": habitat.config, "local": {"type": "native"}},
            "tentacles": {
                "codex": {"type": "codex"},
                "claude": {"type": "claude"},
                "deepseek": {"type": "deepseek"},
                "first": {
                    "type": "acp_agent",
                    "habitat": {"name": "local"},
                    "provider": {"command": "wrapper"},
                    "protected_paths": [".first/token"],
                },
                "second": {
                    "type": "acp_agent",
                    "habitat": {"name": "local"},
                    "provider": {"command": "wrapper"},
                    "protected_paths": [".second/token"],
                },
            },
        }
    )
    monkeypatch.setattr(application, "config", config)
    with patch("logfire.configure"), patch("logging.basicConfig"):
        app = application.create_app()
    monkeypatch.setattr("octomate.habitat.srt.base.platform.system", lambda: "Darwin")
    app.volumes.host_storage.root = habitat.host_path
    manager = app.habitats["native"]
    scope = HabitatScope(user_id=(await a_user()).id)
    owner = manager.residence(scope).habitat
    assert isinstance(owner, SrtHabitat)
    volume = await app.volumes.slot(scope.user_id, "srt")
    home = Path(owner.path(volume))
    work = owner.host_path / "projects" / "work"
    work.mkdir(parents=True)
    result = CommandResult(stdout=str(home), stderr="", exit_code=0)
    monkeypatch.setattr(owner, "run", AsyncMock(return_value=result))
    claude = home / ".claude/.credentials.json"
    paths = {
        home / name
        for name in (
            ".codex/auth.json",
            ".codex/auth.lock",
            ".dsh/.credentials.yaml",
            ".first/token",
            ".second/token",
        )
    }

    def check_policy(runtime: Habitat, expected: set[Path]) -> None:
        assert isinstance(runtime, SrtHabitat)
        assert runtime.settings is not None
        policy = json.loads((Path(runtime.settings.name) / "settings.json").read_text())
        for rule in ("denyRead", "denyWrite"):
            assert {
                Path(entry["path"])
                for entry in policy["filesystem"][rule]
                if isinstance(entry, dict) and entry["literal"]
            } == expected

    async with app.http_client, AsyncExitStack() as stack:
        stack.push_async_callback(manager.close)
        await stack.enter_async_context(manager.enter(scope, uuid7(), volume))
        check_policy(owner, paths | {claude})
        (work / "alias").symlink_to(owner.host_path / "home")
        with pytest.raises(HabitatError, match="habitat owner"):
            async with owner.scope(work, state_paths=(work / "alias",)):
                pytest.fail("A workspace granted access to the legacy home")
        options = ClaudeAgentOptions(
            cwd=work,
            cli_path=owner.config.executable,
            env={"CLAUDE_CONFIG_DIR": str(claude.parent)},
            disallowed_tools=["WebFetch"],
        )
        assert not claude.parent.exists()
        async with claude_workspace(owner, options, use_login=True) as (scoped, launch):
            assert claude.parent.is_dir()
            assert not claude.exists()
            check_policy(scoped, paths)
            assert launch.disallowed_tools == [
                "WebFetch",
                f"Read(/{claude.resolve()})",
                f"Edit(/{claude.resolve()})",
            ]
        assert options.disallowed_tools == ["WebFetch"]
        async with claude_workspace(owner, options, use_login=False) as (scoped, _):
            check_policy(scoped, paths | {claude})
        async with owner.scope(work, read_only=True) as peer:
            check_policy(peer, paths | {claude})
        check_policy(owner, paths | {claude})


@pytest.mark.parametrize("escape", ["workspace", "state", "additional"])
async def test_workspace_scope_rejects_another_owner(
    habitat: SrtHabitat, tmp_path: Path, escape: str
) -> None:
    workspace = habitat.host_path / "work"
    state = habitat.host_path / "home"
    with pytest.raises(HabitatError, match="habitat owner"):
        async with habitat.scope(
            tmp_path / "outside" if escape == "workspace" else workspace,
            state_paths=(tmp_path / "outside" if escape == "state" else state,),
            additional_dirs=(
                tmp_path / "outside" if escape == "additional" else workspace,
            ),
        ):
            pytest.fail("An outside path must not create an execution scope")
