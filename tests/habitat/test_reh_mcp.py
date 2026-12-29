"""Hosted MCP calls borrow only the active invocation of their conversation."""

import asyncio
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastmcp.exceptions import ToolError
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7
from websockets.asyncio.client import ClientConnection

from octomate import Octomate
from octomate.config import OctomateConfig
from octomate.config.habitat import SbxHabitatConfig
from octomate.habitat import HabitatError
from octomate.habitat.reh.client import RehError
from octomate.habitat.sbx import SbxHabitat
from octomate.managers.invocation import Invocation
from octomate.mcp.reh import RehMcpGateway
from octomate.schemas.conversation import Conversation
from octomate.schemas.volumes import Volume
from octomate.schemas.volumes.storage import HostDirectory
from octomate.schemas.workspaces import Workspace, WorkspaceVolumes
from tests.habitat.test_contracts import IMAGE
from tests.support.users import a_user, auth_config
from tests.tools.test_mcp_serving import a_driven_turn


@pytest.mark.parametrize(
    "authority",
    [
        "example.com:1234",
        "user:pass@127.0.0.1:1234",
        "127.0.0.1",
        "127.0.0.1:0",
        "127.0.0.1:65536",
    ],
)
async def test_gateway_rejects_invalid_authority(
    authority: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    broker = RehMcpGateway(AsyncMock(spec=ClientConnection), max_message_bytes=1024)
    address = {"scheme": "http", "authority": authority, "path": "/mcp"}
    rpc = AsyncMock(
        return_value={"gatewayId": "test", "servers": [{"address": address}]}
    )
    monkeypatch.setattr(broker, "call", rpc)
    with pytest.raises(RehError, match="REH MCP gateway"):
        await broker.create_gateway()


async def test_gateway_reuse_requires_a_new_invocation_grant(
    in_memory_engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = Octomate(config=OctomateConfig(auth=auth_config()))
    owner = await a_user("lu", profiles={"im": "alice"})
    await host.projects.create(owner.id, name="visible-project")
    session = await a_driven_turn(host)
    assert session.conversation_id is not None
    habitat = SbxHabitat(
        mode="hosted",
        config=SbxHabitatConfig(image=IMAGE, internet_access=False),
        user_id=owner.id,
        host_path=tmp_path,
    )
    thread_id = uuid7()
    invocation = Invocation(
        id=uuid7(),
        conversation=Conversation(
            id=session.conversation_id, thread_id=thread_id, agent_tentacle_id="codex"
        ),
        workspace=Workspace(
            WorkspaceVolumes(
                thread_id=thread_id,
                volume=Volume(storage=HostDirectory(tmp_path), owner_id=owner.id),
            ),
            habitat,
        ),
    )
    with pytest.raises(HabitatError, match="hosted"):
        await RehMcpGateway.endpoint(
            host,
            replace(
                invocation,
                workspace=replace(
                    invocation.workspace, habitat=replace(habitat, mode="workspace")
                ),
            ),
        )
    with pytest.raises(HabitatError, match="deny-all"):
        await RehMcpGateway.endpoint(host, invocation)
    habitat.config = SbxHabitatConfig(image=IMAGE)
    broker = RehMcpGateway(AsyncMock(spec=ClientConnection), max_message_bytes=1024)
    monkeypatch.setattr(habitat, "rpc", AsyncMock())
    monkeypatch.setattr(RehMcpGateway, "connected", True)
    opening = AsyncMock(return_value=broker)
    monkeypatch.setattr(RehMcpGateway, "open", opening)
    habitat.reh.ready = asyncio.get_running_loop().create_future()
    habitat.reh.ready.set_result("ws://localhost:1234")
    habitat.reh.closed = False
    address = {
        "scheme": "http",
        "authority": "127.0.0.1:1234",
        "path": "/mcp/proof",
    }
    rpc = AsyncMock(
        return_value={"gatewayId": "proof", "servers": [{"address": address}]}
    )
    monkeypatch.setattr(broker, "call", rpc)
    async with habitat.resources:
        url = await RehMcpGateway.endpoint(host, invocation)
        assert url == "http://127.0.0.1:1234/mcp/proof"
        async with host.gateway.bind_invocation(invocation):
            result = await broker.invoke(
                "callToolForServer",
                {"serverId": "octomate", "name": "projects_list", "args": {}},
            )
            assert "visible-project" in str(result)
        next_turn = replace(invocation, id=uuid7())
        async with host.gateway.bind_invocation(next_turn):
            with pytest.raises(ToolError, match="No active"):
                await broker.invoke("listToolsForServer", {"serverId": "octomate"})
            assert await RehMcpGateway.endpoint(host, next_turn) == url
            opening.assert_awaited_once()
            assert await broker.invoke("listToolsForServer", {"serverId": "octomate"})
            session.owner_id = uuid7()
            with pytest.raises(ToolError, match="No active"):
                await broker.invoke("listToolsForServer", {"serverId": "octomate"})
    assert not habitat.reh.gateways
    rpc.assert_awaited_with("mcpGateway", "disposeGateway", "proof")
