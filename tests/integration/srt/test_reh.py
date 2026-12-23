"""Authenticated core RPC, confinement and cleanup against a real SRT remote host."""

import os
from contextlib import nullcontext
from pathlib import Path, PurePosixPath

import anyio
import pytest
from pydantic import SecretStr
from uuid_utils.compat import uuid7

from octomate.config import ClaudeCodeConfig, CodexConfig, DeepseekConfig
from octomate.config.habitat import SrtHabitatConfig
from octomate.habitat.reh.client import RehClient, RehError
from octomate.habitat.reh.commands import RemoteCommands
from octomate.habitat.srt import SrtHabitat
from octomate.schemas.volumes import Volume
from octomate.schemas.volumes.storage import HostDirectory
from tests.habitat.test_reh_commands import check_remote_commands
from tests.habitat.test_reh_connections import check_shared_rpc
from tests.habitat.test_reh_filesystem import (
    check_workspace_filesystem,
    check_workspace_realpaths,
)


@pytest.mark.parametrize("scope", ["owner", "workspace", "read-only"])
async def test_shared_home_protects_credentials_but_keeps_memory_writable(
    habitat: SrtHabitat, scope: str
) -> None:
    await habitat.stop()
    volume = Volume(
        owner_id=habitat.user_id,
        usage="srt",
        storage=HostDirectory(habitat.host_home),
    )
    home = Path(habitat.path(volume))
    work = habitat.host_path / "projects" / "work"
    work.mkdir(parents=True)
    other_homes = [
        habitat.host_path / "home",
        habitat.host_path / "profiles/other",
        habitat.host_path / "profiles/sbx",
    ]
    for directory in other_homes:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "private").write_text("synthetic")
    habitat.protected_paths = frozenset(
        PurePosixPath(path)
        for config in (CodexConfig(), ClaudeCodeConfig(), DeepseekConfig())
        for path in config.protected_paths
    )
    await habitat.prepare(volume)
    assert habitat.environment["HOME"] == str(home)
    for path in habitat.protected_paths:
        (home / path).parent.mkdir(parents=True, exist_ok=True)
        (home / path).write_text("synthetic")
    async with (
        nullcontext(habitat)
        if scope == "owner"
        else habitat.scope(work, read_only=scope == "read-only")
    ) as scoped:
        for directory in other_homes:
            read = await scoped.run(
                ["/bin/cat", str(directory / "private")], workdir=str(work)
            )
            assert read.exit_code != 0
            write = await scoped.run(
                ["/usr/bin/touch", str(directory / "written")], workdir=str(work)
            )
            assert write.exit_code != 0
        for path in habitat.protected_paths:
            credential = str(home / path)
            memory = home / path.parent / "memory"
            read = await scoped.run(["/bin/cat", credential], workdir=str(work))
            assert read.exit_code != 0
            write = await scoped.run(
                ["/bin/sh", "-c", 'echo changed > "$1"', "check", credential],
                workdir=str(work),
            )
            assert write.exit_code != 0
            assert (home / path).read_text() == "synthetic"
            saved = await scoped.run(
                [
                    "/bin/sh",
                    "-c",
                    'echo saved > "$1" && cat "$1"',
                    "check",
                    str(memory),
                ],
                workdir=str(work),
            )
            assert saved.stdout.strip() == "saved"


async def test_commands_and_files_share_reh(tmp_path: Path) -> None:
    executable = os.environ.get("SRT_TEST_EXECUTABLE")
    directory = os.environ.get("SRT_TEST_REH")
    if not executable or not directory:
        pytest.fail("Set SRT_TEST_EXECUTABLE and SRT_TEST_REH for real REH acceptance")
    peer = tmp_path / "peer.txt"
    peer.write_text("outside this owner")
    habitat = SrtHabitat(
        mode="workspace",
        config=SrtHabitatConfig(executable=executable, reh_dir=Path(directory)),
        user_id=uuid7(),
        host_path=tmp_path / "owner",
    )
    try:
        client = await habitat.rpc()
        environment = await client.environment()
        assert environment.os == 2
        assert habitat.reh.client is client
        task, ready = habitat.reh.task, habitat.reh.ready
        assert task is not None
        assert ready is not None
        endpoint = await ready
        with pytest.raises(RehError, match="authentication"):
            await RehClient.open(
                endpoint,
                SecretStr("incorrect"),
                max_message_bytes=habitat.config.rpc_max_message_bytes,
            )
        with pytest.raises(RehError, match="rejected"):
            await client.call(
                "remoteFilesystem",
                "stat",
                [
                    {
                        "$mid": 1,
                        "scheme": "vscode-remote",
                        "authority": "octomate",
                        "path": str(peer.resolve()),
                    }
                ],
            )
        assert await habitat.rpc() is client
        errors: list[str] = []
        payload = bytes(range(256)) * 128
        async with habitat.resident(
            "python",
            "-c",
            'import os,sys; assert not any(os.isatty(i) for i in range(3)); sys.stdout.buffer.write(sys.stdin.buffer.read()); sys.stderr.write("diagnostic\\n")',
            workdir=str(habitat.host_path),
            stderr=errors.append,
        ) as stream:
            await stream.send(payload)
            await stream.send_eof()
            received = bytearray()
            while True:
                try:
                    received.extend(await stream.receive())
                except anyio.EndOfStream:
                    break
        assert received == payload
        assert errors == ["diagnostic"]
        await check_remote_commands(
            RemoteCommands(
                client, str(habitat.reh_directory / "node"), str(habitat.host_path)
            )
        )
        await check_workspace_realpaths(
            habitat, PurePosixPath(habitat.host_path / "resolver")
        )
        await check_workspace_filesystem(
            habitat, PurePosixPath(habitat.host_path / "files")
        )
        result = await habitat.run(
            ["/bin/echo", "rpc-command"], workdir=str(habitat.host_path)
        )
        assert result.stdout.strip() == "rpc-command"
        assert habitat.reh.client is client
        fresh = await check_shared_rpc(
            habitat, PurePosixPath(habitat.host_path / "shared")
        )
    finally:
        await habitat.stop()
    assert task.done()
    assert not fresh.connected
    assert not habitat.processes
    assert isinstance(endpoint, Path)
    assert not endpoint.exists()
    with pytest.raises(ProcessLookupError):
        os.kill(environment.pid, 0)
