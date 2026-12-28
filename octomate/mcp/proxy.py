"""Expose authorized installations as MCP tools and UI resources."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from functools import partial
from typing import Annotated, Literal, NamedTuple
from urllib.parse import unquote

import httpx2
from cachetools import LRUCache
from fastmcp.apps.config import UI_EXTENSION_ID, UI_MIME_TYPE
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ResourceError, ToolError
from fastmcp.resources import Resource
from fastmcp.server.context import Context
from fastmcp.server.dependencies import get_context
from fastmcp.server.providers import Provider
from fastmcp.server.providers.addressing import (
    is_app_tool_with_identity,
    parse_hashed_backend_name,
)
from fastmcp.server.providers.proxy import ProxyClient, ProxyResource, ProxyTool
from fastmcp.server.transforms import GetToolNext, Namespace
from fastmcp.server.transforms.search import BM25SearchTransform, RegexSearchTransform
from fastmcp.tools import Tool, ToolResult
from fastmcp.tools.base import InputRequiredToolResult
from fastmcp.tools.tool_transform import forward_raw
from fastmcp.utilities.versions import VersionSpec
from mcp.client.extension import advertise
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolResult, ToolAnnotations
from mcp.types import Resource as McpResource
from mcp.types import Tool as McpTool
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS
from pydantic import UUID7, JsonValue, TypeAdapter, ValidationError

from octomate.managers.gateway import OctomateSession
from octomate.managers.mcp import McpManager, McpUnavailable
from octomate.mcp.apps import (
    APP_RESOURCE_SCHEME,
    AppProxyResource,
    McpAppRequestMeta,
)
from octomate.mcp.dependencies import InactiveTurn, MissingIdentity, SessionResolver
from octomate.schemas.mcp import Mcp, McpAppToolMeta, NativeAppCall
from octomate.tentacles.agent import NativeTrait

SEARCH_MCP_TOOLS = "mcp_search_tools"
SEARCH_RESULTS: TypeAdapter[str | list[dict[str, JsonValue]]] = TypeAdapter(
    str | list[dict[str, JsonValue]]
)


def installation_prefix(namespace: str) -> str:
    """Join namespace components with the same separator FastMCP uses for tools."""
    return namespace.replace("/", "_")


class WrappedToolKey(NamedTuple):
    installation_id: UUID7
    mode: Literal["auto", "legacy"]
    supports_mcp_apps: bool
    tool_key: str


class WrappedToolEntry(NamedTuple):
    source: McpTool
    wrapped: Tool


class InstalledMcpProvider(Provider):
    """Resolve installations per request; retained tools remain bound to UUIDs."""

    def __init__(
        self,
        manager: McpManager,
        resolve_session: SessionResolver,
    ) -> None:
        super().__init__()
        self.manager: McpManager = manager
        self.resolve_session: SessionResolver = resolve_session
        self.wrapped_tools: LRUCache[WrappedToolKey, WrappedToolEntry] = LRUCache(
            maxsize=4096
        )

    async def installations(self, scope: OctomateSession) -> list[Mcp]:
        instances = await self.manager.list(scope.owner_id, enabled=True)
        origin = self.app_installation
        return [instance for instance in instances if origin in (None, instance.id)]

    @property
    def app_installation(self) -> UUID7 | None:
        try:
            request = get_context().request_context
        except RuntimeError:
            return None
        if (
            request is None
            or not request.meta
            or "octomate/installationId" not in request.meta
        ):
            return None
        try:
            return McpAppRequestMeta.model_validate(request.meta).installation_id
        except ValidationError as error:
            raise ToolError("Invalid MCP app installation context") from error

    @property
    def supports_mcp_apps(self) -> bool:
        try:
            capabilities = get_context().session.client_capabilities
        except RuntimeError:
            return False
        if capabilities is None:
            return False
        ui = (capabilities.extensions or {}).get(UI_EXTENSION_ID, {})
        mime_types = ui.get("mimeTypes")
        return isinstance(mime_types, list) and UI_MIME_TYPE in mime_types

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
            await self.resolve_session(),
            mcp_id=installation_id,
            mode=self.client_mode,
            supports_mcp_apps=self.supports_mcp_apps,
            proxy=True,
        )
        return ProxyClient(
            transport,
            mode=self.client_mode,
            forward_incoming_headers=False,
            extensions=[advertise(UI_EXTENSION_ID, {"mimeTypes": [UI_MIME_TYPE]})]
            if self.supports_mcp_apps
            else [],
        )

    def resolve_native_app_call(self, scope: OctomateSession) -> NativeAppCall | None:
        if (
            not scope.native
            or scope.agents is None
            or self.app_installation is not None
        ):
            return None
        request = get_context().request_context
        if request is None or not request.meta:
            return None
        agent = scope.agents[scope.current_agent_id]
        if not isinstance(agent, NativeTrait):
            return None
        return agent.extract_mcp_app_call_identity(request.meta)

    def proxy_tool(self, instance: Mcp, tool: McpTool) -> Tool:
        key = WrappedToolKey(
            installation_id=instance.id,
            mode=self.client_mode,
            supports_mcp_apps=self.supports_mcp_apps,
            tool_key=tool.name,
        )
        cached = self.wrapped_tools.get(key)
        if cached is not None and cached.source == tool:
            return cached.wrapped
        proxy = ProxyTool.from_mcp_tool(partial(self.client, instance.id), tool)
        meta = dict(proxy.meta or {})
        ui = meta.get("ui")
        if isinstance(ui, dict):
            uri = ui.get("resourceUri")
            if isinstance(uri, str) and uri.startswith("ui://"):
                meta["ui"] = {
                    **ui,
                    "resourceUri": f"ui://{instance.id}/{uri.removeprefix('ui://')}",
                }
        legacy_uri = meta.get("ui/resourceUri")
        if isinstance(legacy_uri, str) and legacy_uri.startswith("ui://"):
            meta["ui/resourceUri"] = (
                f"ui://{instance.id}/{legacy_uri.removeprefix('ui://')}"
            )

        async def invoke(**arguments: JsonValue) -> ToolResult:
            try:
                if self.app_installation not in (None, instance.id):
                    raise ToolError("MCP app callback belongs to another installation")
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
                    native_call=self.resolve_native_app_call(scope)
                    if ui.resource_uri is not None
                    else None,
                )
                return result.model_copy(update={"meta": captured.meta})
            except (McpUnavailable, ValidationError) as error:
                raise ToolError(str(error)) from error
            except (httpx2.HTTPError, MCPError, TimeoutError) as error:
                raise ToolError("MCP upstream request failed") from error

        wrapped = Tool.from_tool(
            proxy, transform_fn=invoke, output_schema=proxy.output_schema, meta=meta
        )
        self.wrapped_tools[key] = WrappedToolEntry(source=tool, wrapped=wrapped)
        return wrapped

    def proxy_resource(self, instance: Mcp, resource: McpResource) -> AppProxyResource:
        proxy = ProxyResource.from_mcp_resource(
            partial(self.client, instance.id), resource
        )
        app = AppProxyResource(
            source=proxy,
            installation_id=instance.id,
            tool_names=partial(self.app_tool_names, instance),
            **proxy.model_dump(),
        )
        return app.model_copy(
            update={
                "uri": f"ui://{instance.id}/{str(resource.uri).removeprefix('ui://')}"
            }
        )

    async def app_tool_names(self, instance: Mcp) -> dict[str, str]:
        catalog = await self.manager.catalog(
            await self.resolve_session(),
            mcp_id=instance.id,
            mode=self.client_mode,
            supports_mcp_apps=self.supports_mcp_apps,
        )
        proxies = [
            ProxyTool.from_mcp_tool(partial(self.client, instance.id), tool)
            for tool in catalog.tools
        ]
        public = await Namespace(installation_prefix(instance.namespace)).list_tools(
            proxies
        )
        names = {
            tool.name: exposed.name
            for tool, exposed in zip(proxies, public, strict=True)
        }
        for tool, exposed in zip(proxies, public, strict=True):
            fastmcp = (tool.meta or {}).get("fastmcp")
            identity = fastmcp.get("tool_hash") if isinstance(fastmcp, dict) else None
            if isinstance(identity, str) and is_app_tool_with_identity(tool, identity):
                names[f"__{identity}_{tool.name}"] = exposed.name
        return names

    async def get_tasks(self) -> list[Tool]:
        """Proxy tools have no local background tasks or startup-time identity."""
        return []

    async def _list_tools(self) -> list[Tool]:
        try:
            scope = await self.resolve_session()
        except (InactiveTurn, MissingIdentity):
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
            if (
                isinstance(name, str)
                and name != SEARCH_MCP_TOOLS
                and parse_hashed_backend_name(name) is None
            ):
                instances = [
                    instance
                    for instance in instances
                    if name.startswith(f"{installation_prefix(instance.namespace)}_")
                ]

        async def discover(instance: Mcp) -> list[Tool]:
            try:
                catalog = await self.manager.catalog(
                    scope,
                    mcp_id=instance.id,
                    mode=self.client_mode,
                    supports_mcp_apps=self.supports_mcp_apps,
                )
            except McpUnavailable:
                return []
            tools = [self.proxy_tool(instance, tool) for tool in catalog.tools]
            return list(
                await Namespace(installation_prefix(instance.namespace)).list_tools(
                    tools
                )
            )

        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(discover(instance)) for instance in instances]
        owners: dict[str, UUID7] = {}
        tools = []
        for instance, task in zip(instances, tasks, strict=True):
            for tool in task.result():
                if tool.name in owners and owners[tool.name] != instance.id:
                    raise ToolError(f"Ambiguous MCP tool name: {tool.name}")
                owners[tool.name] = instance.id
                tools.append(tool)
        return tools

    async def _get_tool(
        self, name: str, version: VersionSpec | None = None
    ) -> Tool | None:
        scope = await self.resolve_session()
        resolved: list[Tool] = []
        for instance in await self.installations(scope):
            prefix = f"{installation_prefix(instance.namespace)}_"
            if not name.startswith(prefix):
                continue
            upstream_name = name.removeprefix(prefix)
            try:
                catalog = await self.manager.catalog(
                    scope,
                    mcp_id=instance.id,
                    mode=self.client_mode,
                    supports_mcp_apps=self.supports_mcp_apps,
                )
            except McpUnavailable:
                continue
            descriptor = catalog.tools_by_name.get(upstream_name)
            if descriptor is None:
                continue
            tool = self.proxy_tool(instance, descriptor)
            if version is not None and not version.matches(tool.version):
                continue
            resolved.append(tool.model_copy(update={"name": name}))
        if len(resolved) > 1:
            raise ToolError(f"Ambiguous MCP tool name: {name}")
        return resolved[0] if resolved else None

    async def _get_tool_by_hash(self, tool_hash: str, tool_name: str) -> Tool | None:
        scope = await self.resolve_session()
        matches = []
        for instance in await self.installations(scope):
            catalog = await self.manager.catalog(
                scope,
                mcp_id=instance.id,
                mode=self.client_mode,
                supports_mcp_apps=self.supports_mcp_apps,
            )
            for descriptor in catalog.tools:
                tool = self.proxy_tool(instance, descriptor)
                if is_app_tool_with_identity(tool, tool_hash):
                    matches.append(tool)
        if len(matches) > 1:
            raise ToolError(f"Ambiguous MCP app tool: {tool_name}")
        return matches[0] if matches else None

    async def _list_resources(self) -> list[Resource]:
        try:
            scope = await self.resolve_session()
        except (InactiveTurn, MissingIdentity):
            return []

        async def discover(instance: Mcp) -> list[Resource]:
            try:
                catalog = await self.manager.catalog(
                    scope,
                    mcp_id=instance.id,
                    mode=self.client_mode,
                    supports_mcp_apps=self.supports_mcp_apps,
                )
            except McpUnavailable:
                return []
            return [
                self.proxy_resource(instance, resource)
                for resource in catalog.resources
            ]

        async with asyncio.TaskGroup() as group:
            tasks = [
                group.create_task(discover(instance))
                for instance in await self.installations(scope)
            ]
        return [resource for task in tasks for resource in task.result()]

    async def _get_resource(
        self, uri: str, version: VersionSpec | None = None
    ) -> Resource | None:
        if not uri.startswith(("ui://", APP_RESOURCE_SCHEME)):
            return None
        scope = await self.resolve_session()
        for instance in await self.installations(scope):
            callback_prefix = f"{APP_RESOURCE_SCHEME}{instance.id}/"
            if uri.startswith(callback_prefix):
                if self.app_installation != instance.id:
                    raise ResourceError(
                        "MCP app resource read requires installation context"
                    )
                proxy = ProxyResource.from_mcp_resource(
                    partial(self.client, instance.id),
                    McpResource(
                        uri=unquote(uri.removeprefix(callback_prefix)), name=uri
                    ),
                )
                if version is not None and not version.matches(proxy.version):
                    return None
                return proxy.model_copy(update={"uri": uri})
            prefix = f"ui://{instance.id}/"
            if not uri.startswith(prefix):
                continue
            resource = self.proxy_resource(
                instance,
                McpResource(
                    uri=f"ui://{uri.removeprefix(prefix)}",
                    name=uri,
                    mime_type=UI_MIME_TYPE,
                ),
            )
            if version is not None and not version.matches(resource.version):
                return None
            return resource
        return None


class ToolSearch(BM25SearchTransform):
    """Add FastMCP regex and ranked search over the caller's visible catalog."""

    def __init__(self) -> None:
        super().__init__(search_tool_name=SEARCH_MCP_TOOLS)

    def _make_search_tool(self) -> Tool:
        async def search_tools(
            ctx: Context,
            query: Annotated[
                str | None, "Natural language query to rank tools by relevance"
            ] = None,
            pattern: Annotated[
                str | None,
                "Case-insensitive regex over one string containing the MCP tool name, "
                "then its description, parameter names and parameter descriptions. "
                "Try a prefix like ^mcp_list and compare the returned names. "
                "Limit 1,000 characters. Lookarounds and backreferences are unsupported.",
            ] = None,
        ) -> str | list[dict[str, JsonValue]]:
            """Find up to five complete tool definitions, including input schemas.

            Provide query, pattern, or both. With both, filter by pattern before
            ranking by query. Invalid, unsupported, or overlong patterns return
            no matches. Try a short keyword before concluding a tool is unavailable.
            """
            if query is None and pattern is None:
                raise ToolError("Provide query, pattern, or both.")
            tools = await self._get_visible_tools(ctx)
            if pattern is not None:
                regex = RegexSearchTransform(
                    max_results=len(tools) if query is not None else self._max_results
                )
                tools = await regex._search(tools, pattern)
            if query is not None:
                tools = await self._search(tools, query)
            return SEARCH_RESULTS.validate_python(await self._render_results(tools))

        return Tool.from_function(
            search_tools,
            name=SEARCH_MCP_TOOLS,
            annotations=ToolAnnotations(read_only_hint=True),
        )

    async def transform_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        return [*tools, self._make_search_tool()]

    async def get_tool(
        self, name: str, call_next: GetToolNext, *, version: VersionSpec | None = None
    ) -> Tool | None:
        if name == SEARCH_MCP_TOOLS:
            return self._make_search_tool()
        return await call_next(name, version=version)
