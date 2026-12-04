"""Expose each authorized installation as ordinary MCP tools."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from functools import partial
from typing import Literal

import httpx2
from fastmcp.apps.config import UI_EXTENSION_ID, UI_MIME_TYPE
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_context
from fastmcp.server.providers import Provider
from fastmcp.server.providers.proxy import ProxyClient, ProxyTool
from fastmcp.server.transforms import GetToolNext, Namespace
from fastmcp.server.transforms.search import RegexSearchTransform
from fastmcp.tools import Tool, ToolResult
from fastmcp.tools.base import InputRequiredToolResult
from fastmcp.tools.tool_transform import forward_raw
from fastmcp.utilities.versions import VersionSpec, version_sort_key
from mcp.client.extension import advertise
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolResult, ToolAnnotations
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS
from pydantic import UUID7, JsonValue, ValidationError

from octomate.managers.gateway import OctomateSession
from octomate.managers.mcp import McpManager, McpUnavailable
from octomate.mcp.gateway import InactiveTurn
from octomate.schemas.mcp import Mcp, McpAppToolMeta

logger = logging.getLogger(__name__)
SEARCH_MCP_TOOLS = "mcp_search_tools"


def installation_prefix(namespace: str) -> str:
    """Encode installation names without the underscore separating tool names.

    Local names contain letters, digits, hyphens and underscores but no dots,
    so replacing underscores with dots preserves distinct installation names.
    """
    return namespace.replace("/", "-").replace("_", ".")


class InstalledMcpProvider(Provider):
    """Resolve installations per request; retained tools remain bound to UUIDs."""

    def __init__(
        self,
        manager: McpManager,
        resolve_session: Callable[[], Awaitable[OctomateSession]],
    ) -> None:
        super().__init__()
        self.manager: McpManager = manager
        self.resolve_session: Callable[[], Awaitable[OctomateSession]] = resolve_session

    async def installations(self, scope: OctomateSession) -> list[Mcp]:
        return await self.manager.list(scope.owner_id, enabled=True)

    @property
    def client_mode(self) -> Literal["auto", "legacy"]:
        try:
            request = get_context().request_context
        except RuntimeError:
            request = None
        # Keep handshake callbacks for older callers; newer callers can also
        # reach installations that only support the handshake protocol.
        return (
            "legacy"
            if request is None
            or request.protocol_version in HANDSHAKE_PROTOCOL_VERSIONS
            else "auto"
        )

    async def client(
        self, installation_id: UUID7
    ) -> ProxyClient[StreamableHttpTransport]:
        # Resolve authorization before FastMCP wraps connection failures.
        transport = await self.manager.transport(
            await self.resolve_session(), mcp_id=installation_id
        )
        return ProxyClient(
            transport,
            mode=self.client_mode,
            forward_incoming_headers=False,
            extensions=[advertise(UI_EXTENSION_ID, {"mimeTypes": [UI_MIME_TYPE]})],
        )

    def proxy_tool(self, instance: Mcp, proxy: Tool) -> Tool:
        tool = proxy.to_mcp_tool()

        async def invoke(**arguments: JsonValue) -> ToolResult:
            try:
                scope = await self.resolve_session()
                user, current = await self.manager.resolve(scope, mcp_id=instance.id)
                ui = McpAppToolMeta.model_validate(tool.meta or {})
                result = await forward_raw(**arguments)
                if isinstance(result, InputRequiredToolResult):
                    return result
                captured = await self.manager.capture_app(
                    scope,
                    user,
                    current,
                    tool,
                    ui,
                    arguments,
                    CallToolResult(
                        content=result.content,
                        structured_content=result.structured_content,
                        is_error=result.is_error,
                        _meta=result.meta,
                    ),
                )
                return result.model_copy(update={"meta": captured.meta})
            except (McpUnavailable, ValidationError) as error:
                raise ToolError(str(error)) from error
            except (httpx2.HTTPError, MCPError, TimeoutError) as error:
                raise ToolError("MCP upstream request failed") from error

        return Tool.from_tool(
            proxy, transform_fn=invoke, output_schema=proxy.output_schema
        )

    async def get_tasks(self) -> list[Tool]:
        """Proxy tools have no local background tasks or startup-time identity."""
        return []

    async def _list_tools(self) -> list[Tool]:
        try:
            scope = await self.resolve_session()
        except InactiveTurn:
            return []

        instances = await self.installations(scope)
        try:
            request = get_context().request_context
        except RuntimeError:
            request = None
        # FastMCP enumerates an unnamespaced mount after a foreign tool lookup misses.
        # That internal lookup must not refresh unrelated upstream catalogs.
        refresh = request is None or request._srctx.method == "tools/list"
        if request is not None and request._srctx.method == "tools/call":
            params = request._srctx.params
            name = params.get("name") if params is not None else None
            if name == SEARCH_MCP_TOOLS:
                refresh = True
            elif isinstance(name, str):
                instances = [
                    instance
                    for instance in instances
                    if name.startswith(f"{installation_prefix(instance.namespace)}_")
                ]

        async def discover(instance: Mcp) -> list[Tool]:
            try:
                catalog = await self.manager.catalog(
                    scope, mcp_id=instance.id, refresh=refresh, mode=self.client_mode
                )
            except McpUnavailable:
                return []
            except (httpx2.HTTPError, MCPError, TimeoutError, RuntimeError) as error:
                logger.warning(
                    "Could not discover MCP installation %s (%s): %s",
                    instance.namespace,
                    instance.id,
                    error,
                )
                return []
            namespace = Namespace(installation_prefix(instance.namespace))
            return list(
                await namespace.list_tools(
                    [
                        self.proxy_tool(
                            instance,
                            ProxyTool.from_mcp_tool(
                                partial(self.client, instance.id), tool
                            ),
                        )
                        for tool in catalog.tools
                    ]
                )
            )

        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(discover(instance)) for instance in instances]
        return [tool for task in tasks for tool in task.result()]

    async def _get_tool(
        self, name: str, version: VersionSpec | None = None
    ) -> Tool | None:
        prefix, separator, upstream_name = name.partition("_")
        if not separator:
            return None
        scope = await self.resolve_session()
        for instance in await self.installations(scope):
            if installation_prefix(instance.namespace) != prefix:
                continue
            catalog = await self.manager.catalog(
                scope, mcp_id=instance.id, mode=self.client_mode
            )
            matches = [
                ProxyTool.from_mcp_tool(partial(self.client, instance.id), tool)
                for tool in catalog.tools
                if tool.name == upstream_name
            ]
            if version is not None:
                matches = [tool for tool in matches if version.matches(tool.version)]
            if not matches:
                return None
            tool = self.proxy_tool(instance, max(matches, key=version_sort_key))
            return tool.model_copy(update={"name": name})
        return None


class ToolSearch(RegexSearchTransform):
    """Add FastMCP's search without hiding tools or adding an invocation tool."""

    def __init__(self) -> None:
        super().__init__(search_tool_name=SEARCH_MCP_TOOLS)

    def _make_search_tool(self) -> Tool:
        return (
            super()
            ._make_search_tool()
            .model_copy(update={"annotations": ToolAnnotations(read_only_hint=True)})
        )

    async def transform_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        return [*tools, self._make_search_tool()]

    async def get_tool(
        self, name: str, call_next: GetToolNext, *, version: VersionSpec | None = None
    ) -> Tool | None:
        if name == SEARCH_MCP_TOOLS:
            return self._make_search_tool()
        return await call_next(name, version=version)
