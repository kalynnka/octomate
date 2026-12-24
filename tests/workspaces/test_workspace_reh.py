"""Native workspace access through a real host REH server."""

import os
from contextlib import ExitStack
from pathlib import Path

import anyio
import pytest
from pydantic import JsonValue
from uuid_utils.compat import uuid7

from octomate.config.habitat import NativeHabitatConfig
from octomate.dependencies import agent_habitat_managers
from octomate.habitat.native import NativeHabitat
from octomate.managers.habitat import HabitatManager
from octomate.schemas.habitat import InvocationScope
from tests.support.workspace_rpc import (
    check_workspace_rpc_protocol,
    check_workspace_search,
)
from tests.workspaces.test_workspace_files import WorkspaceClient, receive, send
from tests.workspaces.test_workspace_files import workspace_client as workspace_client


@pytest.mark.parametrize("workspace_client", ["native"], indirect=True)
@pytest.mark.timeout(120)
async def test_host_reh_lifecycle(workspace_client: WorkspaceClient) -> None:
    directory = os.environ.get("NATIVE_TEST_REH")
    if directory is None:
        pytest.skip("Set NATIVE_TEST_REH to run host REH acceptance")
    c = workspace_client
    manager = HabitatManager(
        NativeHabitatConfig(reh_dir=Path(directory), idle_timeout=0.2),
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
    assert isinstance(habitat, NativeHabitat)
    assert habitat.reh.client is None
    with c.http, ExitStack() as cleanup:
        portal = c.http.portal
        assert portal is not None
        cleanup.callback(portal.call, manager.close)
        invocation = manager.enter(scope, uuid7())
        portal.call(invocation.__aenter__)
        cleanup.callback(portal.call, invocation.__aexit__, None, None, None)
        assert habitat.reh.client is None
        with c.http.websocket_connect(c.url) as first:
            assert receive(first) == ([200], None)
            check_workspace_rpc_protocol(first, c.resource())
            send(first, 1200, "mkdir", [c.resource("drafts")])
            assert receive(first) == ([201, 1200], None)
            entry = c.resource("drafts/empty.txt")
            options: dict[str, JsonValue] = {"create": True, "overwrite": False}
            send(first, 1201, "writeFile", [entry, b"", options])
            assert receive(first) == ([201, 1201], None)
            send(first, 1202, "writeFile", [entry, b"duplicate", options])
            assert receive(first)[0] == [202, 1202]
            assert (c.root / "drafts/empty.txt").read_bytes() == b""
            client = habitat.reh.client
            assert client is not None
            process = portal.call(client.environment)
            assert habitat.reh.ready is not None
            endpoint = habitat.reh.ready.result()
            assert isinstance(endpoint, Path)
            c.principal.scopes = ["api:read"]
            with c.http.websocket_connect(c.url) as second:
                assert receive(second) == ([200], None)
                check_workspace_search(second, c.resource())
                assert len(residence.connections) == 2
                assert habitat.reh.client is client
                assert portal.call(client.environment).pid == process.pid
                send(second, 1, "open", [c.resource("denied"), {"create": True}])
                assert receive(second)[0] == [202, 1]
                assert not (c.root / "denied").exists()
                send(second, 2, "mkdir", [c.resource("denied")])
                assert receive(second)[0] == [202, 2]
                assert not (c.root / "denied").exists()
            assert len(residence.connections) == 1
        portal.call(anyio.sleep, 0.4)
        assert client.connected
        assert residence.idle is None
        portal.call(invocation.__aexit__, None, None, None)

        async def wait_stopped() -> None:
            with anyio.fail_after(10):
                await anyio.sleep(0.3)
                assert residence.stopping is not None
                await residence.stopping
                assert residence.status.phase == "stopped"

        portal.call(wait_stopped)
        assert not client.connected
        assert not await anyio.Path(endpoint.parent).exists()
        with pytest.raises(ProcessLookupError):
            os.kill(process.pid, 0)
        with c.http.websocket_connect(c.url) as resumed:
            assert receive(resumed) == ([200], None)
            fresh = habitat.reh.client
            assert fresh is not None
            assert fresh is not client
            restarted = portal.call(fresh.environment)
    assert not fresh.connected
    assert not residence.needs_cleanup
    with pytest.raises(ProcessLookupError):
        os.kill(restarted.pid, 0)
