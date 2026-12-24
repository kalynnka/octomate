"""Workspace WebSocket sessions against a real confined REH process."""

import os
from contextlib import ExitStack
from pathlib import Path

import anyio
import pytest
from anyio.streams.buffered import BufferedByteReceiveStream
from uuid_utils.compat import uuid7

from octomate.config.habitat import SrtHabitatConfig
from octomate.dependencies import agent_habitat_managers
from octomate.managers.habitat import HabitatManager
from octomate.schemas.habitat import HabitatScope, InvocationScope
from tests.support.workspace_rpc import (
    check_workspace_rpc_protocol,
    check_workspace_search,
)
from tests.workspaces.test_workspace_files import (
    WorkspaceClient,
    receive,
    send,
)
from tests.workspaces.test_workspace_files import workspace_client as workspace_client


@pytest.mark.parametrize("workspace_client", ["native"], indirect=True, ids=["srt"])
async def test_workspace_stdio_round_trip(workspace_client: WorkspaceClient) -> None:
    c = workspace_client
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
    payload = bytes(range(256)) * 128
    try:
        async with manager.connect_stdio(
            c.thread, c.user.id, "/bin/sh", "-c", "pwd; cat"
        ) as stream:
            reader = BufferedByteReceiveStream(stream)
            assert await reader.receive_until(b"\n", 4096) == os.fsencode(
                c.root.resolve()
            )
            await stream.send(payload)
            assert await reader.receive_exactly(len(payload)) == payload
            await stream.send_eof()
            with pytest.raises(anyio.EndOfStream):
                await reader.receive()
        assert not residence.connections
    finally:
        await manager.close()


@pytest.mark.parametrize("workspace_client", ["native"], indirect=True, ids=["srt"])
@pytest.mark.timeout(120)
async def test_live_workspace_sessions(workspace_client: WorkspaceClient) -> None:
    executable = os.environ.get("SRT_TEST_EXECUTABLE")
    directory = os.environ.get("SRT_TEST_REH")
    if not executable or not directory:
        pytest.fail("Set SRT_TEST_EXECUTABLE and SRT_TEST_REH for real REH acceptance")
    c = workspace_client
    manager = HabitatManager(
        SrtHabitatConfig(
            executable=executable, reh_dir=Path(directory), idle_timeout=0.2
        ),
        c.app.nerves.events,
        c.app.workspaces,
        volumes=c.app.volumes,
    )
    c.app.dependency_overrides[agent_habitat_managers] = lambda: dict.fromkeys(
        c.app.agents, manager
    )
    scope = InvocationScope(
        user_id=c.user.id, thread_id=c.thread.id, conversation_id=uuid7()
    )
    residence = manager.residence(scope)
    habitat = residence.habitat
    initial_client = habitat.reh.client
    initial_phase = residence.status.phase
    assert initial_client is None
    assert initial_phase == "unknown"
    with c.http, ExitStack() as cleanup:
        portal = c.http.portal
        assert portal is not None
        cleanup.callback(portal.call, manager.close)
        with c.http.websocket_connect(c.url) as first:
            assert receive(first) == ([200], None)
            check_workspace_rpc_protocol(first, c.resource())
            client = habitat.reh.client
            assert client is not None
            environment = portal.call(client.environment)
            assert len(residence.connections) == 1
            assert residence.status.phase == "ready"
            send(first, 1, "roots", channel="workspace")
            header, roots = receive(first)
            assert header == [201, 1]
            assert isinstance(roots, list)
            assert len(roots) == 1
            resource = c.resource("live.bin")
            payload = bytes(range(256)) * 128
            send(
                first,
                2,
                "writeFile",
                [resource, payload, {"create": True, "overwrite": False}],
            )
            assert receive(first) == ([201, 2], None)
            assert (c.root / "live.bin").read_bytes() == payload
            c.principal.scopes = ["api:read"]
            with c.http.websocket_connect(c.url) as second:
                assert receive(second) == ([200], None)
                check_workspace_search(second, c.resource())
                assert len(residence.connections) == 2
                assert habitat.reh.client is client
                assert portal.call(client.environment).pid == environment.pid
                for request_id, target in enumerate(
                    (resource, c.resource("denied.bin")), start=3
                ):
                    send(
                        second,
                        request_id,
                        "writeFile",
                        [target, b"denied", {"create": True, "overwrite": True}],
                    )
                    assert receive(second)[0] == [202, request_id]
                send(second, 5, "readFile", [resource])
                assert receive(second) == ([201, 5], payload)
            assert len(residence.connections) == 1
            assert not (c.root / "denied.bin").exists()
            invocation = manager.enter(scope, uuid7())
            portal.call(invocation.__aenter__)
            try:
                assert len(residence.invocations) == 1
                assert habitat.reh.client is client
            finally:
                portal.call(invocation.__aexit__, None, None, None)
            assert not residence.invocations
            portal.call(anyio.sleep, 0.5)
            assert residence.idle is None
            assert client.connected
            send(
                first,
                6,
                "writeFile",
                [resource, b"updated", {"create": False, "overwrite": True}],
            )
            assert receive(first) == ([201, 6], None)
            send(first, 7, "readFile", [resource])
            assert receive(first) == ([201, 7], b"updated")
            send(first, 11, "stat", [resource])
            header, info = receive(first)
            assert header == [201, 11]
            assert isinstance(info, dict)
            assert info["type"] == 1
            assert info["size"] == len(b"updated")
            send(first, 8, "readdir", [c.resource()])
            header, entries = receive(first)
            assert header == [201, 8]
            assert isinstance(entries, list)
            assert ["live.bin", 1] in entries
            send(first, 9, "readFile", [c.resource("../outside")])
            assert receive(first)[0] == [202, 9]

        async def wait_stopped() -> None:
            with anyio.fail_after(10):
                await anyio.sleep(0.3)
                assert residence.stopping is not None
                await residence.stopping
                assert residence.status.phase == "stopped"

        portal.call(wait_stopped)
        assert not residence.connections
        assert not client.connected
        stopped_client = habitat.reh.client
        assert stopped_client is None
        with pytest.raises(ProcessLookupError):
            os.kill(environment.pid, 0)
        with c.http.websocket_connect(c.url) as resumed:
            assert receive(resumed) == ([200], None)
            fresh = habitat.reh.client
            assert fresh is not None
            assert fresh is not client
            restarted = portal.call(fresh.environment)
            send(resumed, 10, "readFile", [resource])
            assert receive(resumed) == ([201, 10], b"updated")
    assert not fresh.connected
    assert not residence.connections
    assert not residence.needs_cleanup
    with pytest.raises(ProcessLookupError):
        os.kill(restarted.pid, 0)
