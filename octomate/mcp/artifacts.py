"""Serve saved-app MCP operations through Octomate's existing endpoint."""

from collections.abc import Sequence

from fastmcp.apps import AppConfig
from fastmcp.apps.config import UI_EXTENSION_ID, UI_MIME_TYPE
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from fastmcp.prompts import Prompt
from fastmcp.prompts.base import PromptResult
from fastmcp.resources import Resource, ResourceTemplate
from fastmcp.resources.base import ResourceResult
from fastmcp.server.dependencies import get_access_token, get_context, get_http_headers
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.server.providers.addressing import parse_hashed_backend_name
from fastmcp.server.providers.proxy import (
    ProxyClient,
    ProxyPrompt,
    ProxyProvider,
    ProxyResource,
)
from fastmcp.tools import Tool, ToolResult
from fastmcp.utilities.components import get_fastmcp_metadata
from fastmcp.utilities.versions import VersionSpec
from mcp.client.extension import advertise
from mcp.shared.exceptions import MCPError
from mcp.types import (
    CallToolRequestParams,
    GetPromptRequestParams,
    ListPromptsRequest,
    ListResourcesRequest,
    ListResourceTemplatesRequest,
    ListToolsRequest,
    ReadResourceRequestParams,
)
from mcp.types import Resource as McpResource
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS
from pydantic import UUID7, TypeAdapter, ValidationError

from octomate.managers.artifacts import ArtifactManager, ArtifactUnavailable

ARTIFACT_HEADER = "X-Octomate-Artifact"
ARTIFACT_ID: TypeAdapter[UUID7] = TypeAdapter(UUID7)


class ArtifactMcpMiddleware(Middleware):
    """Bind standard MCP operations to an owned artifact's original installation.

    Clients send `X-Octomate-Artifact` on the existing MCP endpoint. Its bearer
    still requires MCP scope and the endpoint's OAuth audience. FastMCP owns
    protocol handling and proxy execution; no agent or conversation is needed.
    """

    def __init__(self, artifacts: ArtifactManager) -> None:
        self.artifacts: ArtifactManager = artifacts
        self.provider: ProxyProvider = ProxyProvider(self.client, cache_ttl=0)

    @property
    def artifact_id(self) -> UUID7 | None:
        value = get_http_headers().get(ARTIFACT_HEADER.lower())
        if value is None:
            return None
        try:
            return ARTIFACT_ID.validate_python(value)
        except ValidationError as error:
            raise MCPError(-32602, "Invalid artifact identifier") from error

    async def client(self) -> ProxyClient[StreamableHttpTransport]:
        access = get_access_token()
        artifact_id = self.artifact_id
        if artifact_id is None or access is None or access.subject is None:
            raise ArtifactUnavailable("Artifact authorization required")
        transport = await self.artifacts.app_transport(artifact_id, access.subject)
        context = get_context()
        request = context.request_context
        capabilities = context.session.client_capabilities
        ui = (
            (capabilities.extensions or {}).get(UI_EXTENSION_ID, {})
            if capabilities
            else {}
        )
        mime_types = ui.get("mimeTypes")
        return ProxyClient(
            transport,
            mode="legacy"
            if request is None
            or request.protocol_version in HANDSHAKE_PROTOCOL_VERSIONS
            else "auto",
            forward_incoming_headers=False,
            extensions=[advertise(UI_EXTENSION_ID, {"mimeTypes": [UI_MIME_TYPE]})]
            if isinstance(mime_types, list) and UI_MIME_TYPE in mime_types
            else [],
        )

    async def on_request[T, R](
        self, context: MiddlewareContext[T], call_next: CallNext[T, R]
    ) -> R:
        if self.artifact_id is None:
            return await call_next(context)
        if context.method not in {
            "initialize",
            "server/discover",
            "ping",
            "tools/list",
            "tools/call",
            "resources/list",
            "resources/templates/list",
            "resources/read",
            "prompts/list",
            "prompts/get",
        }:
            raise MCPError(-32601, "MCP app method unavailable")
        try:
            return await call_next(context)
        except ArtifactUnavailable as error:
            raise MCPError(-32001, "Artifact installation unavailable") from error

    async def on_list_tools(
        self,
        context: MiddlewareContext[ListToolsRequest],
        call_next: CallNext[ListToolsRequest, Sequence[Tool]],
    ) -> Sequence[Tool]:
        if self.artifact_id is None:
            return await call_next(context)
        tools = []
        for tool in await self.provider.list_tools():
            ui = AppConfig.model_validate((tool.meta or {}).get("ui", {}))
            if ui.visibility is None or "app" in ui.visibility:
                tools.append(tool)
        return tools

    async def on_call_tool(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        if self.artifact_id is None:
            return await call_next(context)
        params = context.message
        version = get_fastmcp_metadata(params.meta).get("version")
        constraint = VersionSpec(eq=version) if isinstance(version, str) else None
        match parse_hashed_backend_name(params.name):
            case None:
                tool = await self.provider.get_tool(params.name, version=constraint)
            case (identity, name):
                tool = await self.provider.get_tool_by_hash(identity, name)
        if tool is None:
            raise ToolError("MCP app tool unavailable")
        listed_version = get_fastmcp_metadata(tool.meta).get("version")
        if constraint and (
            not isinstance(listed_version, str)
            or not constraint.matches(listed_version)
        ):
            raise ToolError("MCP app tool unavailable")
        ui = AppConfig.model_validate((tool.meta or {}).get("ui", {}))
        if ui.visibility is not None and "app" not in ui.visibility:
            raise ToolError("MCP app tool unavailable")
        return await tool.run(params.arguments or {})

    async def on_list_resources(
        self,
        context: MiddlewareContext[ListResourcesRequest],
        call_next: CallNext[ListResourcesRequest, Sequence[Resource]],
    ) -> Sequence[Resource]:
        if self.artifact_id is None:
            return await call_next(context)
        return await self.provider.list_resources()

    async def on_list_resource_templates(
        self,
        context: MiddlewareContext[ListResourceTemplatesRequest],
        call_next: CallNext[ListResourceTemplatesRequest, Sequence[ResourceTemplate]],
    ) -> Sequence[ResourceTemplate]:
        if self.artifact_id is None:
            return await call_next(context)
        return await self.provider.list_resource_templates()

    async def on_read_resource(
        self,
        context: MiddlewareContext[ReadResourceRequestParams],
        call_next: CallNext[ReadResourceRequestParams, ResourceResult],
    ) -> ResourceResult:
        if self.artifact_id is None:
            return await call_next(context)
        resource = ProxyResource.from_mcp_resource(
            self.client,
            McpResource(uri=context.message.uri, name=str(context.message.uri)),
        )
        return await resource.read()

    async def on_list_prompts(
        self,
        context: MiddlewareContext[ListPromptsRequest],
        call_next: CallNext[ListPromptsRequest, Sequence[Prompt]],
    ) -> Sequence[Prompt]:
        if self.artifact_id is None:
            return await call_next(context)
        return await self.provider.list_prompts()

    async def on_get_prompt(
        self,
        context: MiddlewareContext[GetPromptRequestParams],
        call_next: CallNext[GetPromptRequestParams, PromptResult],
    ) -> PromptResult:
        if self.artifact_id is None:
            return await call_next(context)
        prompt = await self.provider.get_prompt(context.message.name)
        if not isinstance(prompt, ProxyPrompt):
            raise MCPError(-32602, "MCP app prompt unavailable")
        return await prompt.render(context.message.arguments or {})
