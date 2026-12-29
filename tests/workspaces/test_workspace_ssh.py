"""Authorization and lifetime of SSH connections through core."""

import socket
from unittest.mock import Mock

import anyio
import asyncssh
import pytest
from anyio.abc import SocketStream
from starlette.testclient import WebSocketDenialResponse
from uuid_utils.compat import uuid7

from octomate.database import async_session
from octomate.habitat.base import HabitatError
from octomate.schemas.thread import Thread
from tests.channels.trunkline.test_oauth import NativeConnection
from tests.channels.trunkline.test_oauth import connected as connected
from tests.channels.trunkline.test_web_app import ConsoleSocket
from tests.managers.test_authorization_routes import BROWSER_HEADERS
from tests.support.users import a_user
from tests.workspaces.test_workspace_files import WorkspaceClient
from tests.workspaces.test_workspace_files import workspace_client as workspace_client

PUBLIC_KEY = asyncssh.generate_private_key("ssh-ed25519").export_public_key().strip()


async def test_editor_requires_a_same_origin_browser_request(
    connected: NativeConnection,
) -> None:
    path = f"/api/workspace/editor?thread_id={uuid7()}"
    assert (await connected.browser.post(path)).status_code == 403
    response = await connected.browser.post(path, headers=BROWSER_HEADERS)
    assert response.status_code == 404
    assert response.json() == {"detail": "Thread not found"}


@pytest.mark.parametrize(
    ("connected", "status"),
    [("api:read api:write", 403), ("habitat:ssh", 404)],
    indirect=["connected"],
)
async def test_ssh_requires_dedicated_api_grant(
    connected: NativeConnection, status: int
) -> None:
    query = f"thread_id={uuid7()}"
    cookie = connected.browser.cookies.get("octomate_access", path="/api")
    for header, expected in [
        ((b"cookie", f"octomate_access={cookie}".encode()), 403),
        ((b"authorization", b"Bearer invalid"), 401),
        (
            (b"authorization", connected.client.headers["Authorization"].encode()),
            status,
        ),
    ]:
        ws = ConsoleSocket(
            connected.server,
            path="/api/workspace/ssh",
            query=query,
            headers=[header, (b"x-octomate-ssh-key", PUBLIC_KEY)],
        )
        await ws.task
        assert ws.outbound.get_nowait()["status"] == expected


async def test_ssh_refuses_invalid_handshakes_before_starting_helper(
    workspace_client: WorkspaceClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = workspace_client
    c.principal.scopes = ["habitat:ssh"]
    connect = Mock()
    monkeypatch.setattr(c.app.workspaces, "connect_ssh", connect)
    path = f"/api/workspace/ssh?thread_id={c.thread.id}"
    valid = {"X-Octomate-SSH-Key": PUBLIC_KEY.decode()}
    if c.remote:
        c.principal.user_id = (await a_user("other")).id
    for headers, expected in [
        ({}, 400),
        ({"X-Octomate-SSH-Key": "ssh-ed25519 malformed"}, 400),
        ({**valid, "Origin": "https://other.example"}, 403),
        (valid, 404 if c.remote else 403),
    ]:
        with (
            pytest.raises(WebSocketDenialResponse) as error,
            c.http.websocket_connect(path, headers=headers),
        ):
            pass
        assert error.value.status_code == expected
    connect.assert_not_called()


@pytest.mark.parametrize("workspace_client", ["remote"], indirect=True)
@pytest.mark.parametrize("promoted", [False, True])
async def test_ssh_requires_an_assigned_project(
    workspace_client: WorkspaceClient, monkeypatch: pytest.MonkeyPatch, promoted: bool
) -> None:
    c = workspace_client
    c.principal.scopes = ["api:read", "habitat:ssh"]
    async with async_session() as session:
        thread = await session.get(Thread, c.thread.id)
        assert thread is not None
        thread.project_id = None
        await session.commit()
    if promoted:
        async with c.app.workspaces.open(c.thread.id, None, c.user.id) as workspace:
            await c.app.workspaces.projects.promote(
                c.user.id, workspace.volume.id, name="saved"
            )

    assert (
        c.http.post(f"/api/workspace/editor?thread_id={c.thread.id}").status_code == 409
    )
    connect = Mock()
    monkeypatch.setattr(c.app.workspaces, "connect_ssh", connect)
    path = f"/api/workspace/ssh?thread_id={c.thread.id}"
    headers = {"X-Octomate-SSH-Key": PUBLIC_KEY.decode()}
    with (
        pytest.raises(WebSocketDenialResponse) as error,
        c.http.websocket_connect(path, headers=headers),
    ):
        pass
    assert error.value.status_code == 409
    connect.assert_not_called()


@pytest.mark.parametrize("workspace_client", ["remote"], indirect=True)
async def test_thread_participation_does_not_grant_shell_access(
    workspace_client: WorkspaceClient,
) -> None:
    c = workspace_client
    c.principal.scopes = ["api:read", "habitat:ssh"]
    owner = await a_user("owner")
    async with async_session() as session:
        thread = await session.get(Thread, c.thread.id)
        assert thread is not None
        thread.owner_id = owner.id
        await session.commit()
    assert (
        c.http.post(f"/api/workspace/editor?thread_id={c.thread.id}").status_code == 403
    )
    with (
        pytest.raises(WebSocketDenialResponse) as error,
        c.http.websocket_connect(
            f"/api/workspace/ssh?thread_id={c.thread.id}",
            headers={"X-Octomate-SSH-Key": PUBLIC_KEY.decode()},
        ),
    ):
        pass
    assert error.value.status_code == 403


@pytest.mark.parametrize("workspace_client", ["remote"], indirect=True)
@pytest.mark.parametrize(
    "ending", ["disconnect", "eof", "text", "oversized", "failure"]
)
async def test_ssh_relay(
    workspace_client: WorkspaceClient, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    c = workspace_client
    c.principal.scopes = ["habitat:ssh"]
    habitat = c.pool.residences[c.user.id].habitat
    local, guest = socket.socketpair()
    async with (
        await SocketStream.from_socket(local) as stream,
        await SocketStream.from_socket(guest) as peer,
    ):
        bootstrap = Mock(return_value=stream)
        if ending == "failure":
            bootstrap.side_effect = HabitatError("private provider details")
        monkeypatch.setattr(habitat, "bootstrap", bootstrap)
        ws = ConsoleSocket(
            c.app,
            path="/api/workspace/ssh",
            query=f"thread_id={c.thread.id}",
            headers=[(b"x-octomate-ssh-key", PUBLIC_KEY + b" client")],
        )
        assert (await ws.outbound.get())["type"] == "websocket.accept"
        if ending == "failure":
            await ws.task
            assert ws.outbound.get_nowait() == {
                "type": "websocket.close",
                "code": 1011,
                "reason": "",
            }
            return
        payload = bytes(range(256))
        ws.inbound.put_nowait({"type": "websocket.receive", "bytes": payload})
        assert await peer.receive() == payload
        assert bootstrap.call_args.args[:3] == ("python", "-I", "-c")
        assert bootstrap.call_args.args[-1] == PUBLIC_KEY.decode()
        assert bootstrap.call_args.kwargs == {
            "workdir": "/volumes/project",
            "env": {"HOME": "/volumes/profiles/sbx"},
        }
        await peer.send(payload[::-1])
        assert (await ws.outbound.get())["bytes"] == payload[::-1]
        match ending:
            case "disconnect":
                await ws.leave()
            case "eof":
                await peer.send_eof()
            case "text":
                ws.inbound.put_nowait({"type": "websocket.receive", "text": "hello"})
            case "oversized":
                ws.inbound.put_nowait(
                    {"type": "websocket.receive", "bytes": bytes(65537)}
                )
        await ws.task
        if ending != "disconnect":
            assert (
                ws.outbound.get_nowait()["code"]
                == {"eof": 1000, "text": 1003, "oversized": 1009}[ending]
            )
        assert ws.outbound.empty()
        with pytest.raises(anyio.EndOfStream):
            await peer.receive()
