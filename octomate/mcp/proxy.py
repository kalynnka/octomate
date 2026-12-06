"""Expose each authorized installation as ordinary MCP tools."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Literal

import httpx2
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_context
from fastmcp.server.providers import Provider
from fastmcp.server.transforms import GetToolNext, Namespace
from fastmcp.server.transforms.search import RegexSearchTransform
from fastmcp.tools import Tool, ToolResult
from fastmcp.tools.base import InputRequiredToolResult
from fastmcp.tools.tool_transform import forward_raw
from fastmcp.utilities.versions import VersionSpec
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolResult, ToolAnnotations
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS
from pydantic import JsonValue, ValidationError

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
        if request is not None and request._srctx.method == "tools/call":
            params = request._srctx.params
            name = params.get("name") if params is not None else None
            if isinstance(name, str) and name != SEARCH_MCP_TOOLS:
                instances = [
                    instance
                    for instance in instances
                    if name.startswith(f"{installation_prefix(instance.namespace)}_")
                ]

        async def discover(instance: Mcp) -> list[Tool]:
            try:
                provider = await self.manager.provide(
                    scope, instance, mode=self.client_mode
                )
                tools = await provider.list_tools()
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
                    [self.proxy_tool(instance, tool) for tool in tools]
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
            provider = await self.manager.provide(
                scope, instance, mode=self.client_mode
            )
            tool = await provider.get_tool(upstream_name, version=version)
            if tool is None:
                return None
            return self.proxy_tool(instance, tool).model_copy(update={"name": name})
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
