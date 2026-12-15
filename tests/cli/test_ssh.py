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


@pytest.mark.timeout(40)
async def test_ssh_proxy_pins_host_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    thread = str(uuid7())
    guest = tmp_path / "guest"
    guest.mkdir()
    runtime = tmp_path / "runtime"
    runtime.mkdir()

    async def relay(ws: ServerConnection) -> None:
        assert ws.request is not None
        assert ws.request.path == f"/api/threads/{thread}/workspace/ssh"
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
        result = CliRunner().invoke(
            app, ["habitat", "ssh-config", thread, "--url", url]
        )
        assert result.exit_code == 0, result.stderr
        assert "old-access" not in result.stdout
        assert store.path.with_suffix(".ed25519").stat().st_mode & 0o777 == 0o600
        config = tmp_path / "config"
        config.write_text(result.stdout)
        command = ["ssh", "-F", str(config), f"octomate-{thread}", "cat"]
        payload = bytes(range(256)) * 512
        for _ in range(2):
            response = await anyio.run_process(command, input=payload, check=False)
            assert response.returncode == 0, response.stderr
            assert response.stdout == payload
        assert (store.path.parent / "known_hosts").is_file()
        (guest / ".octomate/ssh_host_ed25519_key").rename(guest / "previous")
        refused = await anyio.run_process(command, check=False)
        assert refused.returncode != 0
        assert b"Host key verification failed" in refused.stderr
        assert b"old-access" not in refused.stderr
