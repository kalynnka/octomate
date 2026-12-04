"""Exercise the REH distribution shipped by the sbx kit through its published port."""

import os
from contextlib import AsyncExitStack
from pathlib import Path

import anyio
import pytest
from pydantic import SecretStr
from uuid_utils.compat import uuid7

from octomate.config.habitat import SbxHabitatConfig
from octomate.habitat.reh.client import RehClient, RehError
from octomate.habitat.sbx import SbxHabitat
from octomate.schemas.volumes import Volume
from octomate.schemas.volumes.storage import HostDirectory
from tests.habitat.test_reh_connections import check_shared_rpc
from tests.habitat.test_reh_filesystem import (
    check_workspace_filesystem,
    check_workspace_realpaths,
)
from tests.integration.sbx import remove_sandbox


@pytest.mark.timeout(600)
async def test_reh_connections_preserve_service_and_executor(
    tmp_path: Path,
    sbx_cleanup: AsyncExitStack,
) -> None:
    image = os.environ.get("SBX_TEST_IMAGE")
    if not image:
        pytest.fail("Set SBX_TEST_IMAGE to the immutable SDK image reference")
    owner = uuid7()
    home = tmp_path / "home"
    home.mkdir()
    habitat = SbxHabitat(SbxHabitatConfig(image=image), owner, tmp_path)
    sbx_cleanup.push_async_callback(remove_sandbox, habitat)
    sbx_cleanup.push_async_callback(habitat.stop)
    await habitat.prepare(
        Volume(owner_id=owner, usage="home", storage=HostDirectory(home))
    )
    executor = habitat.executor
    client = await habitat.rpc()
    environment = await client.environment()
    assert environment.os == 3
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
    assert await habitat.rpc() is client
    errors: list[str] = []
    payload = bytes(range(256)) * 128
    async with habitat.resident(
        "python",
        "-c",
        'import os,sys; assert not any(os.isatty(i) for i in range(3)); sys.stdout.buffer.write(sys.stdin.buffer.read()); sys.stderr.write("diagnostic\\n")',
        workdir=str(habitat.mount_path),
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
    await check_workspace_realpaths(habitat, habitat.mount_path / "resolver")
    await check_workspace_filesystem(habitat, habitat.mount_path / "files")
    assert habitat.executor is executor
    result = await habitat.run(
        ["/bin/echo", "executor-retained"], workdir=str(habitat.mount_path)
    )
    assert result.stdout.strip() == "executor-retained"
    assert habitat.executor is executor
    assert habitat.reh.client is client
    fresh = await check_shared_rpc(habitat, habitat.mount_path / "shared")
    await habitat.stop()
    assert task.done()
    assert not fresh.connected
    assert habitat.reh.client is None
