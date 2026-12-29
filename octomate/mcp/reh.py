"""Expose Octomate through the hosted runtime's loopback MCP gateway."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import CallToolResult
from pydantic import HttpUrl, JsonValue, ValidationError
from pydantic_core import to_jsonable_python
from websockets.exceptions import ConnectionClosed

from octomate.config.habitat import SbxHabitatConfig
from octomate.habitat import HabitatError, ManagedHabitat
from octomate.habitat.reh.client import RehClient, RehError, RpcValue, encode
from octomate.mcp.dependencies import SessionResolver
from octomate.mcp.server import OCTOMATE_SERVER_NAME, octomate_mcp

if TYPE_CHECKING:
    from octomate.base import Octomate
    from octomate.managers.gateway import OctomateSession
    from octomate.managers.invocation import Invocation

logger = logging.getLogger(__name__)


@dataclass
class RehMcpGateway(RehClient):
    """One broker connection per conversation. REH scopes callbacks to the connection."""

    gateway_id: str | None = field(default=None, init=False)
    url: str = field(init=False, repr=False)
    server: FastMCP = field(init=False, repr=False)
    resolve: SessionResolver | None = field(default=None, init=False, repr=False)
    calls: dict[int, asyncio.Task[None]] = field(default_factory=dict, init=False)

    @classmethod
    async def endpoint(cls, host: Octomate, invocation: Invocation) -> str:
        habitat = invocation.habitat
        if (
            not isinstance(habitat, ManagedHabitat)
            or invocation.habitat.mode != "hosted"
        ):
            raise HabitatError("REH MCP requires a hosted habitat")
        if (
            isinstance(habitat.config, SbxHabitatConfig)
            and not habitat.config.internet_access
        ):
            raise HabitatError(
                "Core access is blocked by this sandbox's deny-all network policy"
            )
        conversation_id = invocation.conversation.id
        invocation_id = invocation.id

        async def resolve() -> OctomateSession:
            session = host.gateway.get(conversation_id)
            if (
                session is None
                or session.native
                or session.owner_id != habitat.user_id
                or session.invocation is None
                or session.invocation.id != invocation_id
                or session.invocation.habitat is not habitat
            ):
                raise ToolError("No active Octomate invocation for this gateway")
            return session

        await habitat.rpc()
        reh = habitat.reh
        async with reh.lock:
            broker = reh.gateways.get(conversation_id)
            if broker is None or not broker.connected:
                ready = reh.ready
                if ready is None or reh.closed:
                    raise HabitatError("Remote host is closed")
                broker = await cls.open(
                    await ready,
                    reh.token,
                    max_message_bytes=habitat.config.rpc_max_message_bytes,
                )
                try:
                    await broker.create_gateway()
                except BaseException:
                    await broker.close()
                    raise
                reh.gateways[conversation_id] = broker
                habitat.resources.callback(reh.gateways.pop, conversation_id, None)
                habitat.resources.push_async_callback(broker.close)
            broker.resolve = resolve
            broker.server = octomate_mcp(
                resolve,
                host.threads,
                host.nerves,
                artifacts=host.artifacts,
                conversations=host.conversations,
                files=host.files,
                manager=host.mcp,
                projects=host.projects,
                skills=host.skills,
                users=host.users,
                volumes=host.volumes,
            )
            return broker.url

    async def create_gateway(self) -> None:
        result = await self.call("mcpGateway", "createGateway", {})
        match result:
            case {
                "gatewayId": str(gateway_id),
                "servers": [
                    {
                        "address": {
                            "scheme": "http",
                            "authority": str(authority),
                            "path": str(path),
                        }
                    }
                ],
            } if path.startswith("/"):
                try:
                    url = HttpUrl(f"http://{authority}{path}")
                except ValidationError:
                    raise RehError("Invalid REH MCP gateway URL") from None
                if not url.port or authority != f"127.0.0.1:{url.port}":
                    raise RehError("Expected a loopback REH MCP gateway")
                self.gateway_id = gateway_id
                self.url = str(url)
            case _:
                raise RehError("Invalid REH MCP gateway response")

    def dispatch(self, header: list[int | str], body: RpcValue) -> None:
        match header:
            case [100, int(i), "mcpGatewayToolBroker", str(method)]:
                if i in self.calls:
                    raise RehError("Duplicate MCP broker call")
                self.calls[i] = asyncio.create_task(
                    self.respond(i, method, body, self.resolve)
                )
                self.calls[i].add_done_callback(lambda _: self.calls.pop(i, None))
            case [101, int(i)]:
                if task := self.calls.get(i):
                    task.cancel()
            case [102, _, "mcpGatewayToolBroker", _] | [103, _]:
                # The server catalog is fixed for this connection.
                return
            case _:
                super().dispatch(header, body)

    async def respond(
        self, i: int, method: str, body: RpcValue, binding: SessionResolver | None
    ) -> None:
        try:
            if binding is not self.resolve:
                raise ToolError("Octomate invocation changed")
            result: JsonValue = await self.invoke(method, body)
            kind = 201
        except Exception as error:
            if not isinstance(error, ToolError):
                logger.exception("REH MCP request failed")
            kind = 202
            result = {
                "name": "Error",
                "message": str(error)
                if isinstance(error, ToolError)
                else "Octomate MCP request failed",
                "stack": [],
            }
        try:
            await self.send(1, encode([kind, i]) + encode(result))
        except ConnectionClosed:
            return

    async def invoke(self, method: str, body: RpcValue) -> JsonValue:
        if method == "listServers":
            return [{"id": OCTOMATE_SERVER_NAME, "label": OCTOMATE_SERVER_NAME}]
        if not isinstance(body, dict) or body.get("serverId") != OCTOMATE_SERVER_NAME:
            raise ToolError("Unknown MCP server")
        if self.resolve is None:
            raise ToolError("No active Octomate invocation for this gateway")
        server = self.server
        await self.resolve()
        match method, body:
            case "listToolsForServer", _:
                result = [tool.to_mcp_tool() for tool in await server.list_tools()]
            case "callToolForServer", {"name": str(name), "args": dict(args)}:
                response = await server.call_tool(name, args)
                result = CallToolResult.model_validate(
                    {
                        "content": response.content,
                        "structuredContent": response.structured_content,
                        "isError": response.is_error,
                        "_meta": response.meta,
                    }
                )
            case "listResourcesForServer", _:
                result = [
                    resource.to_mcp_resource()
                    for resource in await server.list_resources()
                ]
            case "listResourceTemplatesForServer", _:
                result = [
                    template.to_mcp_template()
                    for template in await server.list_resource_templates()
                ]
            case "readResourceForServer", {"uri": str(uri)}:
                resource = await server.read_resource(uri)
                result = resource.to_mcp_result(uri)
            case _:
                raise ToolError("Unsupported MCP gateway request")
        payload: JsonValue = to_jsonable_python(
            result, by_alias=True, exclude_none=True
        )
        return payload

    async def close(self) -> None:
        self.resolve = None
        try:
            if self.connected and self.gateway_id is not None:
                await self.call("mcpGateway", "disposeGateway", self.gateway_id)
        finally:
            await super().close()
            for task in self.calls.values():
                task.cancel()
            await asyncio.gather(*self.calls.values(), return_exceptions=True)
