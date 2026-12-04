"""Authenticated core RPC, confinement and cleanup against a real SRT remote host."""

import os
from pathlib import Path, PurePosixPath

import anyio
import pytest
from pydantic import SecretStr
from uuid_utils.compat import uuid7

from octomate.config.habitat import SrtHabitatConfig
from octomate.habitat.reh.client import RehClient, RehError
from octomate.habitat.reh.commands import RemoteCommands
from octomate.habitat.srt import SrtHabitat
from tests.habitat.test_reh_commands import check_remote_commands
from tests.habitat.test_reh_connections import check_shared_rpc
from tests.habitat.test_reh_filesystem import (
    check_workspace_filesystem,
    check_workspace_realpaths,
)


async def test_commands_and_files_share_reh(tmp_path: Path) -> None:
    executable = os.environ.get("SRT_TEST_EXECUTABLE")
    directory = os.environ.get("SRT_TEST_REH")
    if not executable or not directory:
        pytest.fail("Set SRT_TEST_EXECUTABLE and SRT_TEST_REH for real REH acceptance")
    peer = tmp_path / "peer.txt"
    peer.write_text("outside this owner")
    habitat = SrtHabitat(
        SrtHabitatConfig(executable=executable, reh_dir=Path(directory)),
        uuid7(),
        tmp_path / "owner",
    )
    try:
        client = await habitat.rpc()
        environment = await client.environment()
        assert environment.os == 2
        assert habitat.executor is None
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
        assert habitat.executor is None
        result = await habitat.run(
            ["/bin/echo", "rpc-command"], workdir=str(habitat.host_path)
        )
        assert result.stdout.strip() == "rpc-command"
        assert habitat.executor is None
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
