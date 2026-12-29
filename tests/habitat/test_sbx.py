from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock, MagicMock

import anyio
import pytest
from anyio.streams.buffered import BufferedByteReceiveStream
from pydantic import BaseModel, HttpUrl, SecretStr
from uuid_utils.compat import uuid7

import octomate.habitat.sbx.base as sbx_module
from octomate.config.habitat import SbxHabitatConfig
from octomate.habitat import HabitatError
from octomate.habitat.base import ProxidCredential
from octomate.habitat.sbx import SbxHabitat
from octomate.managers.invocation import Invocation
from octomate.schemas.conversation import Conversation
from octomate.schemas.volumes import Volume
from octomate.schemas.volumes.storage import HostDirectory
from octomate.schemas.workspaces import Workspace, WorkspaceVolumes
from tests.habitat.test_contracts import IMAGE
from tests.support.managers import a_project


class ProcessInfo(BaseModel):
    pid: int
    argv: list[str]
    environment: dict[str, str]
    tty: list[bool]


@pytest.mark.parametrize("environment_path", ["environments", "cache"])
def test_volume_paths_and_invocation_context_are_guest_local(
    tmp_path: Path, environment_path: str
) -> None:
    owner = uuid7()
    thread = uuid7()
    root = tmp_path / "Users" / "operator" / "private-repository" / str(owner)
    habitat = SbxHabitat(
        mode="hosted",
        config=SbxHabitatConfig(image=IMAGE),
        user_id=owner,
        host_path=root,
    )
    trees = [
        Volume(
            owner_id=owner,
            thread_id=thread,
            usage="tree",
            storage=HostDirectory(root / "tree" / str(uuid7())),
        )
        for _ in range(2)
    ]
    home = Volume(
        owner_id=owner, usage="sbx", storage=HostDirectory(root / "profiles/sbx")
    )
    environments = Volume(
        owner_id=owner,
        usage="environments",
        storage=HostDirectory(root / environment_path),
    )
    habitat.mounts.update(
        home=habitat.path(home), environments=habitat.path(environments)
    )
    projects = [a_project(tmp_path / name) for name in ("primary", "additional")]
    invocation = Invocation(
        id=uuid7(),
        conversation=Conversation(thread_id=thread, agent_tentacle_id="codex"),
        workspace=Workspace(
            WorkspaceVolumes(
                thread_id=thread,
                volume=trees[0],
                additional_volumes=trees[1:],
                project=projects[0],
                additional_projects=projects[1:],
                home=home,
                environments=environments,
            ),
            habitat,
        ),
    )
    assert invocation.cwd == PurePosixPath("/volumes/tree") / trees[0].path.name
    assert invocation.additional_dirs == [
        PurePosixPath("/volumes/tree") / trees[1].path.name,
    ]
    assert invocation.home == PurePosixPath("/volumes/profiles/sbx")
    assert invocation.habitat.environment == {
        "HOME": "/volumes/profiles/sbx",
        "OCTOMATE_ENVIRONMENTS_DIR": f"/volumes/{environment_path}",
        "UV_CACHE_DIR": f"/volumes/{environment_path}/uv",
        "npm_config_cache": f"/volumes/{environment_path}/npm",
        "npm_config_store_dir": f"/volumes/{environment_path}/pnpm",
    }
    assert json.loads(invocation.project_context.split("\n", 1)[1]) == [
        {"name": project.name, "path": str(habitat.path(tree))}
        for project, tree in zip(projects, trees, strict=True)
    ]
    assert str(root) not in invocation.project_context
    assert invocation.workspace.storage.path == trees[0].path


async def test_start_requires_the_owner_home_volume(tmp_path: Path) -> None:
    habitat = SbxHabitat(
        mode="hosted",
        config=SbxHabitatConfig(image=IMAGE),
        user_id=uuid7(),
        host_path=tmp_path,
    )
    with pytest.raises(HabitatError, match="owner home volume"):
        await habitat.start()


@pytest.mark.parametrize("escape", ["owner", "outside", "symlink"])
def test_volume_mapping_rejects_other_owners_and_storage_escapes(
    tmp_path: Path, escape: str
) -> None:
    owner = uuid7()
    root = tmp_path / "owner"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    path = {"owner": root / "tree", "outside": outside, "symlink": root / "link"}[
        escape
    ]
    volume = Volume(
        owner_id=uuid7() if escape == "owner" else owner, storage=HostDirectory(path)
    )
    habitat = SbxHabitat(
        mode="hosted",
        config=SbxHabitatConfig(image=IMAGE),
        user_id=owner,
        host_path=root,
    )
    with pytest.raises(HabitatError, match="owner's own volumes"):
        habitat.path(volume)


@pytest.fixture
def sandbox(tmp_path: Path) -> SbxHabitat:
    executable = tmp_path / "fake sbx"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, os, signal, sys\n"
        "args = sys.argv[1:]\n"
        "if args[1] == 'many':\n"
        "    print('\\n'.join(map(str, range(100))))\n"
        "    sys.exit(0)\n"
        "if args[1] == 'fail':\n"
        "    print('synthetic-secret', file=sys.stderr)\n"
        "    print('synthetic-secret')\n"
        "    sys.exit(7)\n"
        "if args[1] == 'wait':\n"
        "    signal.pause()\n"
        "if args[1] == 'exec' and args[-1] == 'fail':\n"
        "    sys.stderr.write('x' * 70000 + '\\nsynthetic-secret')\n"
        "    sys.exit(7)\n"
        "print(json.dumps(dict(pid=os.getpid(), argv=args, environment=dict(os.environ), "
        "tty=[os.isatty(0), os.isatty(1)])), flush=True)\n"
        "if args[1] == 'exec':\n"
        "    for line in sys.stdin.buffer:\n"
        "        sys.stdout.buffer.write(line)\n"
        "        sys.stdout.buffer.flush()\n"
    )
    executable.chmod(0o755)
    return SbxHabitat(
        mode="hosted",
        config=SbxHabitatConfig(image=IMAGE, executable=str(executable)),
        user_id=uuid7(),
        host_path=tmp_path / "root",
        mounts={
            "home": PurePosixPath(tmp_path / "root" / "home"),
            "environments": None,
            "attachments": None,
            "tmp": None,
            "working": {},
        },
    )


def test_core_address_uses_the_host_port_and_refuses_offline_policy(
    sandbox: SbxHabitat,
) -> None:
    sandbox.config = sandbox.config.model_copy(
        update={"core_address": HttpUrl("http://192.0.2.10:8123")}
    )
    assert sandbox.core_url == "http://host.docker.internal:8123"
    sandbox.config = sandbox.config.model_copy(update={"internet_access": False})
    with pytest.raises(HabitatError, match="deny-all network policy"):
        _ = sandbox.core_url


@pytest.mark.parametrize("internet_access", [True, False])
@pytest.mark.parametrize("telemetry", [None, "0", "1"])
async def test_sh_preserves_named_arguments_and_filters_host_environment(
    sandbox: SbxHabitat,
    monkeypatch: pytest.MonkeyPatch,
    internet_access: bool,
    telemetry: str | None,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-secret")
    monkeypatch.setenv("OCTOMATE_DB_URL", "synthetic-secret")
    if telemetry is None:
        monkeypatch.delenv("SBX_NO_TELEMETRY", raising=False)
    else:
        monkeypatch.setenv("SBX_NO_TELEMETRY", telemetry)
    name = "literal spaces; $(false)"
    result = ProcessInfo.model_validate_json(
        await sandbox.control(
            "create",
            "/kit",
            kit_arg=["image=literal spaces; $(false)", "id=$literal"],
            deny_network=[] if internet_access else ["**"],
            name=name,
            pull="missing",
            skills="off",
            no_progress=True,
        )
    )
    assert result.argv == [
        "--debug=false",
        "create",
        "/kit",
        "--kit-arg=image=literal spaces; $(false)",
        "--kit-arg=id=$literal",
        *([] if internet_access else ["--deny-network=**"]),
        f"--name={name}",
        "--pull=missing",
        "--skills=off",
        "--no-progress",
    ]
    assert "ANTHROPIC_API_KEY" not in result.environment
    assert "OCTOMATE_DB_URL" not in result.environment
    assert result.environment.get("SBX_NO_TELEMETRY") == telemetry
    assert result.tty == [False, False]


async def test_sh_attachment_preserves_duplex_bytes_and_eof(
    sandbox: SbxHabitat, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-secret")
    async with sandbox.bootstrap(
        "python",
        "-c",
        "literal spaces; $(false)",
        workdir="/workspace",
        env={"INVOCATION": "literal value"},
    ) as stream:
        receive = BufferedByteReceiveStream(stream)
        async with asyncio.timeout(5):
            info = ProcessInfo.model_validate_json(
                await receive.receive_until(b"\n", 65536)
            )
            assert info.tty == [False, False]
            assert "ANTHROPIC_API_KEY" not in info.environment
            assert "OCTOMATE_DB_URL" not in info.environment
            assert info.argv == [
                "--debug=false",
                "exec",
                "--interactive",
                "--workdir=/workspace",
                "--env=INVOCATION=literal value",
                sandbox.id,
                "python",
                "-c",
                "literal spaces; $(false)",
            ]
            for payload in (b"first", b"\x00\xff\rsecond"):
                await stream.send(payload + b"\n")
                assert await receive.receive_until(b"\n", 65536) == payload
            await stream.send_eof()
            with pytest.raises(anyio.EndOfStream):
                await receive.receive()
    with pytest.raises(ProcessLookupError):
        os.kill(info.pid, 0)


async def test_sh_failure_keeps_stderr_in_diagnostics(
    sandbox: SbxHabitat, caplog: pytest.LogCaptureFixture
) -> None:
    with pytest.raises(HabitatError, match=r"failed \(exit 7\)") as failure:
        await sandbox.control("fail")
    assert "synthetic-secret" not in str(failure.value)
    assert "synthetic-secret" in caplog.text


async def test_command_stdout_is_not_limited_by_the_stderr_tail(
    sandbox: SbxHabitat,
) -> None:
    output = await sandbox.control("many")
    assert output.decode().splitlines() == [str(index) for index in range(100)]


async def test_attachment_delivers_stderr_and_reports_nonzero_exit(
    sandbox: SbxHabitat, caplog: pytest.LogCaptureFixture
) -> None:
    lines: list[str] = []
    with pytest.raises(HabitatError, match=r"failed \(exit 7\)") as failure:
        async with sandbox.bootstrap("fail", workdir="/workspace", stderr=lines.append):
            pass
    assert lines == ["x" * 70000, "synthetic-secret"]
    assert "synthetic-secret" not in str(failure.value)
    assert "synthetic-secret" in caplog.text


async def test_attachment_logs_stderr_without_replacing_the_callers_error(
    sandbox: SbxHabitat, caplog: pytest.LogCaptureFixture
) -> None:
    error = RuntimeError("SDK initialization failed")
    # The caller must fail inside the live transport to exercise its cleanup.
    with pytest.raises(RuntimeError, match="SDK initialization failed") as failure:  # noqa: PT012
        async with sandbox.bootstrap("fail", workdir="/workspace") as stream:
            with pytest.raises(anyio.EndOfStream):
                await stream.receive()
            raise error
    assert failure.value is error
    assert "synthetic-secret" in caplog.text


@pytest.mark.parametrize("cancel", [False, True])
async def test_command_context_reaps_its_child_without_stopping_the_vm(
    sandbox: SbxHabitat, cancel: bool
) -> None:
    started: asyncio.Future[ProcessInfo] = asyncio.Future()

    async def run() -> None:
        async with sandbox.bootstrap("cat", workdir="/workspace") as stream:
            receive = BufferedByteReceiveStream(stream)
            started.set_result(
                ProcessInfo.model_validate_json(
                    await receive.receive_until(b"\n", 65536)
                )
            )
            if cancel:
                await asyncio.Future[None]()

    task = asyncio.create_task(run())
    info = await asyncio.wait_for(started, 5)
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        await task
    with pytest.raises(ProcessLookupError):
        os.kill(info.pid, 0)


async def test_stream_close_with_cancelled_receive_reaps_child(
    sandbox: SbxHabitat,
) -> None:
    async with sandbox.bootstrap("cat", workdir="/workspace") as stream:
        receive = BufferedByteReceiveStream(stream)
        info = ProcessInfo.model_validate_json(
            await receive.receive_until(b"\n", 65536)
        )
        reading = asyncio.create_task(receive.receive())
        try:
            await anyio.wait_all_tasks_blocked()
            reading.cancel()
            # Close before the cancelled socket waiter has resumed its cleanup.
            await stream.aclose()
        finally:
            reading.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reading
    with pytest.raises(ProcessLookupError):
        os.kill(info.pid, 0)


@pytest.mark.parametrize(
    ("urls", "reason"),
    [
        (["http://api.example"], "HTTPS"),
        (["https://*.example"], "exact"),
        (["https://a.example", "https://b.example"], "one exact"),
    ],
)
async def test_invalid_credential_scope_never_reaches_sbx(
    sandbox: SbxHabitat,
    monkeypatch: pytest.MonkeyPatch,
    urls: list[str],
    reason: str,
) -> None:
    cli = MagicMock()
    monkeypatch.setattr(sandbox, "cli", cli)
    credential = ProxidCredential(
        endpoints=tuple(HttpUrl(url) for url in urls), key=SecretStr("synthetic")
    )
    with pytest.raises(HabitatError, match=reason):
        async with sandbox.resident("codex", workdir="/", credential=credential):
            pytest.fail("invalid credential accepted")
    cli.assert_not_called()


async def test_failed_guest_launch_releases_only_its_credential(
    sandbox: SbxHabitat,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli = MagicMock()
    process = AsyncMock(returncode=0)
    cli.return_value.__aenter__.return_value = process
    cleanup = AsyncMock()
    monkeypatch.setattr(sandbox, "cli", cli)
    monkeypatch.setattr(sandbox, "control", cleanup)
    monkeypatch.setattr(
        sandbox, "rpc", AsyncMock(side_effect=HabitatError("launch failed"))
    )
    credential = ProxidCredential(
        endpoints=(HttpUrl("https://api.example/v1/responses"),),
        key=SecretStr("synthetic-private-key"),
    )
    with pytest.raises(HabitatError, match="launch failed"):
        async with sandbox.resident("codex", workdir="/", credential=credential):
            pytest.fail("guest started")
    scope = (f"--sandbox={sandbox.id}", f"--placeholder={credential.placeholder}")
    cli.assert_called_once_with(
        "--no-input",
        "secret",
        "set-custom",
        *scope,
        "--host=api.example",
        "--value-stdin",
        stdin=asyncio.subprocess.PIPE,
    )
    process.communicate.assert_awaited_once_with(b"synthetic-private-key")
    cleanup.assert_awaited_once_with("secret", "rm", "--force", *scope)


async def test_concurrent_commands_have_independent_lifetimes(
    sandbox: SbxHabitat,
) -> None:
    async with sandbox.bootstrap("cat", workdir="/workspace") as first:
        receive = BufferedByteReceiveStream(first)
        first_info = ProcessInfo.model_validate_json(
            await receive.receive_until(b"\n", 65536)
        )
        async with sandbox.bootstrap("cat", workdir="/workspace") as second:
            second_info = ProcessInfo.model_validate_json(
                await BufferedByteReceiveStream(second).receive_until(b"\n", 65536)
            )
            assert first_info.pid != second_info.pid
        with pytest.raises(ProcessLookupError):
            os.kill(second_info.pid, 0)
        await first.send(b"still running\n")
        assert await receive.receive_until(b"\n", 65536) == b"still running"
    with pytest.raises(ProcessLookupError):
        os.kill(first_info.pid, 0)


@pytest.mark.parametrize("cancel", [False, True])
async def test_sh_timeout_and_cancellation_reap_child(
    sandbox: SbxHabitat, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    monkeypatch.setattr(sbx_module, "COMMAND_TIMEOUT", 5 if cancel else 0.3)
    started = asyncio.Future[int]()
    launch = sandbox.cli

    @asynccontextmanager
    async def cli(*args: str) -> AsyncGenerator[asyncio.subprocess.Process]:
        async with launch(*args) as process:
            started.set_result(process.pid)
            yield process

    monkeypatch.setattr(sandbox, "cli", cli)
    task = asyncio.create_task(sandbox.control("wait"))
    try:
        async with asyncio.timeout(5):
            pid = await started
            if cancel:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with pytest.raises(HabitatError, match="timed out"):
                    await task
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError, HabitatError):
            await task


@pytest.mark.parametrize("attach", [False, True])
async def test_missing_sbx_has_an_actionable_error(
    tmp_path: Path, attach: bool
) -> None:
    sandbox = SbxHabitat(
        mode="hosted",
        config=SbxHabitatConfig(image=IMAGE, executable=str(tmp_path / "missing")),
        user_id=uuid7(),
        host_path=tmp_path / "root",
        mounts={
            "home": PurePosixPath(tmp_path / "root" / "home"),
            "environments": None,
            "attachments": None,
            "tmp": None,
            "working": {},
        },
    )
    if attach:
        with pytest.raises(HabitatError, match="configured executable"):
            async with sandbox.bootstrap("cat", workdir="/workspace"):
                pytest.fail("missing executable launched")
    else:
        with pytest.raises(HabitatError, match="configured executable"):
            await sandbox.control("version")


async def test_published_service_uses_assigned_loopback_port_and_unpublishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    command = AsyncMock(
        return_value=b'[{"host_ip":"127.0.0.1","host_port":42123,"sandbox_port":41234,"protocol":"tcp4"}]'
    )
    monkeypatch.setattr(SbxHabitat, "control", command)
    habitat = SbxHabitat(
        mode="hosted",
        config=SbxHabitatConfig(image=IMAGE),
        user_id=uuid7(),
        host_path=tmp_path,
        mounts={
            "home": PurePosixPath(tmp_path),
            "environments": None,
            "attachments": None,
            "tmp": None,
            "working": {},
        },
    )

    async def consume() -> None:
        async with habitat.publish(41234) as endpoint:
            assert endpoint == "http://127.0.0.1:42123"
            raise RuntimeError("consumer failed")

    with pytest.raises(RuntimeError, match="consumer failed"):
        await consume()
    assert [call.args for call in command.await_args_list] == [
        ("ports", habitat.id, "--publish", "41234/tcp4", "--json"),
        ("ports", habitat.id, "--unpublish", "41234/tcp4"),
    ]
