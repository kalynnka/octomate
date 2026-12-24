"""Exercise a workspace SSH session through core and the confined provider stream."""

import asyncio
import os
import shlex
import socket
from contextlib import AsyncExitStack
from pathlib import Path

import anyio
import asyncssh
import pytest

from octomate.config.agents import (
    AgentConfig,
    ClaudeCodeConfig,
    CodexConfig,
    DeepseekConfig,
)
from octomate.config.habitat import SrtHabitatConfig
from octomate.dependencies import agent_habitat_managers
from octomate.habitat.srt import SrtHabitat
from octomate.managers.habitat import HabitatManager
from octomate.schemas.habitat import HabitatScope
from tests.channels.trunkline.test_web_app import ConsoleSocket
from tests.support.agents import FakeAgent
from tests.workspaces.test_workspace_files import WorkspaceClient
from tests.workspaces.test_workspace_files import workspace_client as workspace_client


@pytest.mark.parametrize("workspace_client", ["native"], indirect=True, ids=["srt"])
@pytest.mark.timeout(60)
async def test_workspace_ssh(
    workspace_client: WorkspaceClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = workspace_client
    agent = c.app.agents["inkling"]
    agent.config = AgentConfig(type="retired", protected_paths=(".retired/token",))
    await c.app.volumes.slot(c.user.id, "srt")
    agent.config = CodexConfig()
    for config in (ClaudeCodeConfig(), DeepseekConfig()):
        connected = FakeAgent(id=config.type, octomate=c.app)
        connected.config = config
        c.app.connect(connected)
    for variable in (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "DEEPSEEK_API_KEY",
        "OCTOMATE_CLI_TOKEN",
    ):
        monkeypatch.setenv(variable, "synthetic")
    sibling = c.root.parent / "unselected"
    sibling.mkdir()
    (sibling / "data").write_text("other project\n")
    operator = tmp_path / "operator" / ".codex/auth.json"
    native = c.app.workspaces.root(c.user.id) / "profiles/native/.codex/auth.json"
    sbx = c.app.workspaces.root(c.user.id) / "profiles/sbx/.codex/auth.json"
    for path in (operator, native, sbx):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("synthetic")
    manager = HabitatManager(
        SrtHabitatConfig(
            executable=os.environ["SRT_TEST_EXECUTABLE"],
            reh_dir=Path(os.environ["SRT_TEST_REH"]),
        ),
        c.app.nerves.events,
        c.app.workspaces,
        volumes=c.app.volumes,
    )
    residence = manager.residence(
        HabitatScope(user_id=c.user.id, thread_id=c.thread.id)
    )
    c.app.dependency_overrides[agent_habitat_managers] = lambda: dict.fromkeys(
        c.app.agents, manager
    )
    c.principal.scopes = ["habitat:ssh"]
    key = asyncssh.generate_private_key("ssh-ed25519")
    client, relay = socket.socketpair()
    relay.setblocking(False)
    loop = asyncio.get_running_loop()
    async with AsyncExitStack() as resources:
        resources.push_async_callback(manager.close)
        resources.enter_context(client)
        resources.enter_context(relay)
        habitat = residence.habitat
        assert isinstance(habitat, SrtHabitat)
        profile = habitat.host_home
        hidden = [
            profile / ".codex/auth.json",
            profile / ".codex/auth.lock",
            profile / ".claude/.credentials.json",
            profile / ".dsh/.credentials.yaml",
            profile / ".retired/token",
        ]
        for target in hidden:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("synthetic")
        (profile / "notes").write_text("profile\n")
        link = c.root / "linked"
        link.symlink_to(hidden[0])
        ws = ConsoleSocket(
            c.app,
            path=f"/api/threads/{c.thread.id}/workspace/ssh",
            headers=[(b"x-octomate-ssh-key", key.export_public_key().strip())],
        )
        resources.push_async_callback(ws.leave)
        assert (await ws.outbound.get())["type"] == "websocket.accept"
        async with anyio.create_task_group() as tasks:

            async def send() -> None:
                while data := await loop.sock_recv(relay, 65536):
                    await ws.inbound.put({"type": "websocket.receive", "bytes": data})
                tasks.cancel_scope.cancel()

            async def receive() -> None:
                while (frame := await ws.outbound.get())["type"] == "websocket.send":
                    await loop.sock_sendall(relay, frame["bytes"])
                relay.shutdown(socket.SHUT_WR)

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
                assert habitat.protected_paths is not None
                assert {profile / p for p in habitat.protected_paths} == set(hidden)
                await connection.run(
                    'test -z "$OPENAI_API_KEY$ANTHROPIC_API_KEY$DEEPSEEK_API_KEY$OCTOMATE_CLI_TOKEN"'
                    ' && test -n "$OCTOMATE_ENVIRONMENTS_DIR"'
                    ' && touch "$HOME/editor-state" && echo saved > workspace-file',
                    check=True,
                )
                assert (profile / "editor-state").exists()
                assert (c.root / "workspace-file").read_text() == "saved\n"
                visible = await connection.run(
                    shlex.join(["cat", str(profile / "notes"), str(sibling / "data")]),
                    check=True,
                )
                assert visible.stdout == "profile\nother project\n"
                await check_private_files(
                    connection, *hidden, link, operator, native, sbx
                )
                await check_server_upload(
                    connection, profile, *hidden, link, operator, native, sbx
                )
                await check_socket_forwarding(connection)
    assert not residence.connections


async def check_private_files(
    connection: asyncssh.SSHClientConnection, *paths: Path
) -> None:
    for target in paths:
        read = await connection.run(shlex.join(["cat", str(target)]))
        assert read.exit_status != 0
        write = await connection.run(f"echo modified > {shlex.quote(str(target))}")
        assert write.exit_status != 0
        assert target.read_text() == "synthetic"


async def check_server_upload(
    connection: asyncssh.SSHClientConnection, profile: Path, *hidden: Path
) -> None:
    async with connection.start_sftp_client() as client:
        server = profile / ".vscode-server"
        await client.mkdir(server)
        async with client.open(server / "server.tar.gz", "wb") as archive:
            await archive.write(b"server archive")
        assert (server / "server.tar.gz").read_bytes() == b"server archive"
        for target in hidden:
            with pytest.raises(asyncssh.SFTPError):
                await client.open(target, "rb")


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
