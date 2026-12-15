"""SRT policy and ownership checks without installing or launching a runtime."""

import asyncio
import json
import signal
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock, Mock

import anyio
import pytest
from pydantic import ValidationError
from pydantic_ai.workspaces import CommandResult
from uuid_utils.compat import uuid7

from octomate.config.habitat import SrtHabitatConfig
from octomate.habitat import HabitatError, WorkspaceHabitat
from octomate.habitat.reh.client import RehClient
from octomate.habitat.srt import SrtHabitat
from octomate.schemas.volumes import Volume
from octomate.schemas.volumes.storage import HostDirectory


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
    config = SrtHabitatConfig(denied_domains=[domain])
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
        SrtHabitatConfig(denied_domains=[domain])


def test_srt_domains_reject_non_strings() -> None:
    with pytest.raises(ValidationError):
        SrtHabitatConfig.model_validate({"denied_domains": [123]})


@pytest.fixture
def habitat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SrtHabitat:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "index.js").write_text("")
    executable = runtime / "cli.js"
    executable.write_text("")
    monkeypatch.setattr(
        "octomate.habitat.srt.base.shutil.which",
        lambda value: "/usr/bin/true" if value == "node" else value,
    )
    return SrtHabitat(
        config=SrtHabitatConfig(executable=str(executable)),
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
        settings = Path(habitat.settings.name)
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
    monkeypatch.setattr("octomate.habitat.srt.base.shutil.which", lambda _: None)
    with pytest.raises(HabitatError, match="Install SRT"):
        await habitat.prepare()
    assert habitat.settings is None
    monkeypatch.setattr(
        "octomate.habitat.srt.base.shutil.which",
        lambda value: "/usr/bin/true" if value == "node" else value,
    )
    try:
        await habitat.prepare()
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
    habitat.config = habitat.config.model_copy(update={"reh_dir": tmp_path / "reh"})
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
            assert isinstance(scoped, WorkspaceHabitat)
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
            assert Path("/trusted-runtime") in scoped.config.read_paths
            assert habitat.config.read_paths == []
            assert habitat.settings is None
            raise RuntimeError("turn failed")
    assert settings is not None
    assert temporary is not None
    assert not await anyio.Path(settings).exists()
    assert not await anyio.Path(temporary).exists()
    assert await anyio.Path(state / "history").read_text() == "retained"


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


@pytest.mark.parametrize("redirect", ["profile", "alias", "mount", "home"])
async def test_editor_scope_rejects_redirected_volumes_and_home(
    habitat: SrtHabitat, monkeypatch: pytest.MonkeyPatch, redirect: str
) -> None:
    monkeypatch.setattr("octomate.habitat.srt.base.platform.system", lambda: "Darwin")
    project = habitat.host_path / "projects" / "selected"
    project.mkdir(parents=True)
    primary = Volume(owner_id=habitat.user_id, storage=HostDirectory(project))
    profile = habitat.host_path / "profiles" / "srt"
    profile.mkdir(parents=True)
    extra = habitat.host_path / "tree" / "second"
    extra.parent.mkdir()
    match redirect:
        case "profile":
            extra = profile
        case "alias":
            extra.symlink_to(profile)
        case "mount":
            habitat.mounts["working"][primary.id] = PurePosixPath(profile)
        case "home":
            (habitat.host_path / ".editor").symlink_to(profile)
    additional = Volume(owner_id=habitat.user_id, storage=HostDirectory(extra))
    await habitat.prepare()
    try:
        reason = "symlinks" if redirect == "home" else "working volume"
        with pytest.raises(HabitatError, match=reason):
            async with habitat.editor_scope(uuid7(), primary, additional):
                pytest.fail("Editor admitted a redirected storage path")
    finally:
        await habitat.stop()


async def test_workspace_scope_retains_mounted_home_and_cache(
    habitat: SrtHabitat,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("octomate.habitat.srt.base.platform.system", lambda: "Darwin")
    workspace = habitat.host_path / "work"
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
