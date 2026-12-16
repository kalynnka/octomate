"""One SSH helper per stdio connection, with no network listener."""

import asyncio
import sys
from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory

import asyncssh
import pytest

from octomate.habitat import ssh


@pytest.fixture
def client_key() -> asyncssh.SSHKey:
    return asyncssh.generate_private_key("ssh-ed25519")


@pytest.fixture
def proxy(
    client_key: asyncssh.SSHKey, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[list[str]]:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    with TemporaryDirectory(dir="/tmp") as runtime:
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(Path(runtime).resolve()))
        yield [
            sys.executable,
            "-I",
            ssh.__file__,
            client_key.export_public_key().decode().strip(),
        ]


async def test_rejects_another_client_key(proxy: list[str]) -> None:
    with pytest.raises(asyncssh.PermissionDenied):
        await asyncssh.connect(
            "habitat",
            proxy_command=proxy,
            username="octomate",
            known_hosts=None,
            agent_path=None,
            client_keys=[asyncssh.generate_private_key("ssh-ed25519")],
        )


async def test_command_streams_and_host_identity(
    client_key: asyncssh.SSHKey, proxy: list[str], tmp_path: Path
) -> None:
    payload = bytes(range(256)) * 512
    host = ssh.host_key().convert_to_public()
    async with asyncssh.connect(
        "habitat",
        proxy_command=proxy,
        username="octomate",
        known_hosts=([host], [], []),
        client_keys=[client_key],
        encoding=None,
    ) as connection:
        result = await connection.run(
            "cat; printf diagnostic >&2; exit 17", input=payload, encoding=None
        )
        assert result.stdout == payload
        assert result.stderr == b"diagnostic"
        assert result.exit_status == 17
        shell = await connection.run(input=b"pwd\n", encoding=None)
        assert shell.stdout == f"{tmp_path}\n".encode()


async def test_only_forwards_editor_runtime_sockets(
    client_key: asyncssh.SSHKey, proxy: list[str]
) -> None:
    async def greet(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"ready")
        await writer.drain()
        writer.close()

    async with asyncssh.connect(
        "habitat",
        proxy_command=proxy,
        username="octomate",
        known_hosts=None,
        client_keys=[client_key],
    ) as connection:
        env = await connection.run('printf %s "$XDG_RUNTIME_DIR"', check=True)
        runtime = Path(str(env.stdout))
        outside = runtime.parent / "private.sock"
        editor = runtime / "editor.sock"
        alias = runtime / "alias.sock"
        alias.symlink_to(outside)
        async with (
            await asyncio.start_unix_server(greet, path=editor),
            await asyncio.start_unix_server(greet, path=outside),
        ):
            channel, sender = await connection.open_unix_connection(str(editor))
            assert await channel.read() == b"ready"
            sender.close()
            for target in (outside, alias):
                with pytest.raises(asyncssh.ChannelOpenError):
                    await connection.open_unix_connection(str(target))
            with pytest.raises(asyncssh.ChannelOpenError):
                await connection.open_connection("127.0.0.1", 22)
