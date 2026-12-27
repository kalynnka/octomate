"""Run system OpenSSH through its generated ProxyCommand and the guest helper."""

import sys
import time
from pathlib import Path

import anyio
import pytest
from octomate_cli.main import app
from typer.testing import CliRunner
from uuid_utils.compat import uuid7
from websockets.asyncio.server import ServerConnection, serve

from octomate.habitat import ssh
from tests.cli.test_cli_auth import saved_login


@pytest.mark.parametrize("command", ["ssh-config", "ssh-proxy"])
def test_rejects_cleartext_remote(command: str) -> None:
    result = CliRunner().invoke(
        app, ["habitat", command, str(uuid7()), "--url", "http://octomate.test"]
    )
    assert result.exit_code != 0
    assert "HTTPS" in result.stderr


async def test_ssh_login_installs_one_include_for_separate_servers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    config = tmp_path / ".ssh/config"
    config.parent.mkdir()
    original = b"ServerAliveInterval 31\nHost *\n    User existing"
    config.write_bytes(original)
    thread = uuid7()
    servers = {
        "https://api.octomate.test": "30b91d027b6599c481e380b5c94f94ed",
        "https://other.test": "dd94d8fd9aa77b790c248a437eaa7613",
    }
    for server in servers:
        saved_login(server=server, ssh=True, expires_at=time.time() + 3600)
        for _ in range(2):
            result = CliRunner().invoke(app, ["login", "--ssh", "--url", server])
            assert result.exit_code == 0, result.output
    for server, suffix in servers.items():
        host = f"{thread}.{suffix}.octomate.invalid"
        effective = await anyio.run_process(["ssh", "-G", "-F", str(config), host])
        assert b"user octomate\n" in effective.stdout
        assert b"old-access" not in effective.stdout
        assert f"--url {server} ".encode() in effective.stdout
    assert config.read_bytes().endswith(original)
    assert config.read_bytes().count(b"Include ") == 1
    assert config.stat().st_mode & 0o777 == 0o600
    unrelated = await anyio.run_process(["ssh", "-G", "-F", str(config), "other.test"])
    assert b"user existing\n" in unrelated.stdout
    assert b"serveraliveinterval 31\n" in unrelated.stdout
    assert b"ssh-proxy" not in unrelated.stdout


def test_ssh_login_leaves_symlinked_config_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    config = tmp_path / ".ssh/config"
    config.parent.mkdir()
    target = tmp_path / "dotfiles"
    target.write_text("Host example\n")
    config.symlink_to(target)
    store = saved_login(ssh=True, expires_at=time.time() + 3600)
    result = CliRunner().invoke(app, ["login", "--ssh", "--url", store.server])
    assert result.exit_code != 0
    assert "symlink" in result.stderr
    assert config.is_symlink()
    assert target.read_text() == "Host example\n"


@pytest.mark.parametrize("automatic", [True, False])
@pytest.mark.timeout(40)
async def test_ssh_proxy_pins_host_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, automatic: bool
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    thread = str(uuid7())
    guest = tmp_path / "guest"
    guest.mkdir()
    runtime = tmp_path / "runtime"
    runtime.mkdir()

    async def relay(ws: ServerConnection) -> None:
        assert ws.request is not None
        assert ws.request.path == f"/api/workspace/ssh?thread_id={thread}"
        assert ws.request.headers["Authorization"] == "Bearer old-access"
        public_key = ws.request.headers["X-Octomate-SSH-Key"]
        async with (
            await anyio.open_process(
                [sys.executable, "-I", ssh.__file__, public_key],
                cwd=guest,
                env={"HOME": str(guest), "XDG_RUNTIME_DIR": str(runtime)},
            ) as process,
            anyio.create_task_group() as tasks,
        ):

            async def output() -> None:
                assert process.stdout is not None
                async for data in process.stdout:
                    await ws.send(data)
                tasks.cancel_scope.cancel()

            tasks.start_soon(output)
            assert process.stdin is not None
            async for frame in ws:
                assert isinstance(frame, bytes)
                await process.stdin.send(frame)
            await process.stdin.aclose()

    async with serve(relay, "127.0.0.1", 0) as server:
        url = f"http://127.0.0.1:{next(iter(server.sockets)).getsockname()[1]}"
        store = saved_login(server=url, ssh=True, expires_at=time.time() + 3600)
        if automatic:
            result = CliRunner().invoke(app, ["login", "--ssh", "--url", url])
            config = tmp_path / ".ssh/config"
            host = f"linux.{thread}.{store.path.stem[:32]}.octomate.invalid"
        else:
            result = CliRunner().invoke(
                app, ["habitat", "ssh-config", thread, "--url", url]
            )
            config = tmp_path / "config"
            config.write_text(result.stdout)
            host = f"octomate-{thread}"
        assert result.exit_code == 0, result.stderr
        assert "old-access" not in result.stdout
        assert store.path.with_suffix(".ed25519").stat().st_mode & 0o777 == 0o600
        command = ["ssh", "-F", str(config), host, "cat"]
        payload = bytes(range(256)) * 512
        for _ in range(2):
            response = await anyio.run_process(command, input=payload, check=False)
            assert response.returncode == 0, response.stderr
            assert response.stdout == payload
        archive = tmp_path / "server.tar.gz"
        archive.write_bytes(payload)
        upload = await anyio.run_process(
            ["scp", "-F", str(config), str(archive), f"{host}:./"],
            check=False,
        )
        assert upload.returncode == 0, upload.stderr
        assert (guest / archive.name).read_bytes() == payload
        assert (store.path.parent / "known_hosts").is_file()
        (guest / ".octomate/ssh_host_ed25519_key").rename(guest / "previous")
        refused = await anyio.run_process(command, check=False)
        assert refused.returncode != 0
        assert b"Host key verification failed" in refused.stderr
        assert b"old-access" not in refused.stderr
        if automatic:
            thread = str(uuid7())
            for prefix in ("macos.", ""):
                command[-2] = (
                    f"{prefix}{thread}.{store.path.stem[:32]}.octomate.invalid"
                )
                response = await anyio.run_process(command, input=payload)
                assert response.stdout == payload
