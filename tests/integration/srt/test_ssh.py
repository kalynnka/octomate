"""Exercise a workspace SSH session through the confined provider stream."""

import asyncio
import os
import socket
from contextlib import AsyncExitStack
from pathlib import Path

import anyio
import asyncssh
import pytest

from octomate.config.habitat import SrtHabitatConfig
from octomate.managers.habitat import HabitatManager
from octomate.schemas.habitat import HabitatScope
from tests.workspaces.test_workspace_files import WorkspaceClient
from tests.workspaces.test_workspace_files import workspace_client as workspace_client


@pytest.mark.parametrize("workspace_client", ["native"], indirect=True, ids=["srt"])
@pytest.mark.timeout(60)
async def test_workspace_ssh(workspace_client: WorkspaceClient, tmp_path: Path) -> None:
    c = workspace_client
    manager = HabitatManager(
        SrtHabitatConfig(
            executable=os.environ["SRT_TEST_EXECUTABLE"],
            reh_dir=Path(os.environ["SRT_TEST_REH"]),
        ),
        c.app.nerves.events,
        c.app.workspaces,
    )
    residence = manager.residence(
        HabitatScope(user_id=c.user.id, thread_id=c.thread.id)
    )
    residence.habitat.host_path = tmp_path
    key = asyncssh.generate_private_key("ssh-ed25519")
    client, relay = socket.socketpair()
    relay.setblocking(False)
    loop = asyncio.get_running_loop()
    async with AsyncExitStack() as resources:
        resources.push_async_callback(manager.close)
        resources.enter_context(client)
        resources.enter_context(relay)
        async with (
            manager.connect_ssh(
                c.thread, c.user.id, key.export_public_key().decode()
            ) as stream,
            anyio.create_task_group() as tasks,
        ):

            async def send() -> None:
                while data := await loop.sock_recv(relay, 65536):
                    await stream.send(data)
                await stream.send_eof()

            async def receive() -> None:
                async for data in stream:
                    await loop.sock_sendall(relay, data)

            tasks.start_soon(send)
            tasks.start_soon(receive)
            async with asyncssh.connect(
                "habitat",
                sock=client,
                username="octomate",
                client_keys=[key],
                known_hosts=None,
            ) as connection:
                result = await connection.run("pwd", check=True)
                assert result.stdout == f"{c.root}\n"
                await check_socket_forwarding(connection)
        assert not residence.connections


async def check_socket_forwarding(connection: asyncssh.SSHClientConnection) -> None:
    async with connection.create_process(
        """python -I -c '
import os, socket
path = os.environ["XDG_RUNTIME_DIR"] + "/editor.sock"
with socket.socket(socket.AF_UNIX) as server:
    server.bind(path)
    server.listen()
    print(path, flush=True)
    with server.accept()[0] as peer:
        peer.sendall(b"ready")
'"""
    ) as editor:
        path = await editor.stdout.readline()
        reader, writer = await connection.open_unix_connection(path.strip())
        assert await reader.read() == b"ready"
        writer.close()
