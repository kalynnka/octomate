"""Serve explicit artifact uploads and saved-app operations over MCP."""

import base64
from asyncio import TaskGroup
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Sequence
from contextlib import asynccontextmanager, contextmanager, nullcontext
from io import BytesIO
from typing import Annotated, Literal, NotRequired, TypedDict

from arcanus import Page
from fastapi import UploadFile
from fastmcp import FastMCP
from fastmcp.apps import AppConfig
from fastmcp.apps.config import UI_EXTENSION_ID, UI_MIME_TYPE
from fastmcp.dependencies import Depends
from fastmcp.exceptions import ToolError
from fastmcp.prompts import Prompt
from fastmcp.prompts.base import PromptResult
from fastmcp.resources import Resource, ResourceTemplate
from fastmcp.resources.base import ResourceResult
from fastmcp.server.dependencies import get_access_token, get_context, get_http_headers
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.server.providers.addressing import parse_hashed_backend_name
from fastmcp.server.providers.proxy import (
    ProxyPrompt,
    ProxyProvider,
    ProxyResource,
)
from fastmcp.tools import Tool, ToolResult
from fastmcp.utilities.components import get_fastmcp_metadata
from fastmcp.utilities.versions import VersionSpec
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
from pydantic import (
    UUID7,
    AnyHttpUrl,
    BaseModel,
    Field,
    TypeAdapter,
    ValidationError,
    WithJsonSchema,
)
from sqlalchemy.exc import IntegrityError
from starlette.datastructures import Headers

from octomate.config import AttachmentConfig
from octomate.managers.artifacts import ArtifactManager, ArtifactUnavailable
from octomate.managers.files import CHUNK_SIZE, FileLimitExceeded
from octomate.managers.gateway import OctomateSession
from octomate.schemas.artifacts import (
    ArtifactVariant,
    FileArtifact,
    HtmlArtifact,
    McpAppArtifact,
    McpAppArtifactMetadata,
    UploadedArtifactMetadata,
)

ARTIFACT_HEADER = "X-Octomate-Artifact"
ARTIFACT_ID: TypeAdapter[UUID7] = TypeAdapter(UUID7)


class ArtifactUpload(TypedDict):
    """Explicit file contents; never a path for the server to read."""

    filename: Annotated[
        str, Field(description="Filename including its extension, without directories.")
    ]
    content: Annotated[
        str, Field(description="UTF-8 text or base64-encoded file contents.")
    ]
    encoding: NotRequired[Literal["utf-8", "base64"]]
    content_type: NotRequired[
        Annotated[
            str,
            Field(
                description="Optional MIME type; takes precedence over filename detection."
            ),
        ]
    ]


class ArtifactResult(BaseModel):
    artifact: Annotated[
        UploadedArtifactMetadata | McpAppArtifactMetadata, Field(discriminator="kind")
    ] = Field(
        description="Owned artifact metadata without content or saved invocations."
    )
    url: AnyHttpUrl = Field(
        description="Owner-authenticated download or viewer URL. Download URLs change when content is replaced."
    )


@contextmanager
def artifact_upload(
    payload: ArtifactUpload, limits: AttachmentConfig
) -> Generator[UploadFile]:
    """Bound explicit MCP uploads before handing their contents to storage."""
    content = payload["content"]
    match payload.get("encoding", "utf-8"):
        case "base64":
            if len(content) > limits.max_message_size:
                raise FileLimitExceeded("Base64 payload exceeds the message limit")
            # Four Base64 characters represent three bytes, minus any padding.
            padding = content[-2:].count("=")
            if (len(content) - padding) * 3 // 4 > limits.max_file_size:
                raise FileLimitExceeded("File exceeds the upload limit")
            stream = BytesIO(base64.b64decode(content, validate=True))
        case "utf-8":
            if len(content) > limits.max_file_size:
                raise FileLimitExceeded("File exceeds the upload limit")
            stream = BytesIO()
            for offset in range(0, len(content), CHUNK_SIZE):
                chunk = content[offset : offset + CHUNK_SIZE].encode("utf-8")
                if stream.tell() + len(chunk) > limits.max_file_size:
                    raise FileLimitExceeded("File exceeds the upload limit")
                stream.write(chunk)
            stream.seek(0)

    with stream:
        yield UploadFile(
            stream,
            filename=payload["filename"],
            headers=Headers({"content-type": payload["content_type"]})
            if "content_type" in payload
            else None,
        )


@asynccontextmanager
async def artifact_tool_errors() -> AsyncGenerator[None]:
    """Translate expected CRUD refusals at the MCP boundary."""
    try:
        yield
    except (ArtifactUnavailable, FileNotFoundError, ValueError) as error:
        raise ToolError(str(error)) from error
    except IntegrityError as error:
        raise ToolError(
            "Artifact or file is still referenced and cannot be removed"
        ) from error


def artifacts_mcp(
    resolve_session: Callable[[], Awaitable[OctomateSession]],
    *,
    manager: ArtifactManager,
) -> FastMCP:
    """Expose owner-scoped uploads without creating message or ledger entries."""
    server = FastMCP("artifacts")

    def resolve_origin() -> AnyHttpUrl:
        origin = manager.config.viewer_origin
        if origin is None:
            raise ToolError(
                "Configure artifacts.viewer_origin before sharing artifact links"
            )
        return origin

    async def result(artifact: ArtifactVariant, origin: AnyHttpUrl) -> ArtifactResult:
        match artifact:
            case FileArtifact() | HtmlArtifact():
                stored = await manager.files.get(
                    artifact.file_id, owner_id=artifact.owner_id
                )
                metadata = UploadedArtifactMetadata(
                    id=artifact.id,
                    owner_id=artifact.owner_id,
                    title=artifact.title,
                    created_at=artifact.created_at,
                    kind=artifact.kind,
                    file_id=stored.id,
                    filename=stored.name,
                    media_type=stored.media_type,
                    size=stored.size,
                )
                path = (
                    f"/api/files/{artifact.file_id}/content"
                    if isinstance(artifact, FileArtifact)
                    else f"{manager.config.path}/{artifact.id}"
                )
            case McpAppArtifact():
                metadata = McpAppArtifactMetadata.model_validate(
                    artifact, from_attributes=True
                )
                path = f"{manager.config.path}/{artifact.id}"
        return ArtifactResult(
            artifact=metadata, url=AnyHttpUrl(f"{str(origin).rstrip('/')}{path}")
        )

    @server.tool(
        name="artifact_create",
        annotations={"destructiveHint": False, "idempotentHint": False},
    )
    @artifact_tool_errors()
    async def create(
        title: Annotated[str, Field(min_length=1)],
        file: ArtifactUpload,
        scope: OctomateSession = Depends(resolve_session),  # noqa: B008
        origin: AnyHttpUrl = Depends(resolve_origin),  # noqa: B008
    ) -> ArtifactResult:
        """Upload a file or image and return a link for its owner. Use base64 for binary files.

        HTML uploads become HTML artifacts. Share the returned URL in a normal message;
        this tool does not send a message or grant other users access.
        """
        with artifact_upload(file, manager.files.attachments) as uploaded:
            artifact = await manager.create(
                await scope.owner(), title=title, file=uploaded
            )
        return await result(artifact, origin)

    @server.tool(name="artifact_get", annotations={"readOnlyHint": True})
    @artifact_tool_errors()
    async def get(
        artifact_id: Annotated[
            UUID7, WithJsonSchema({"type": "string", "format": "uuid"})
        ],
        scope: OctomateSession = Depends(resolve_session),  # noqa: B008
        origin: AnyHttpUrl = Depends(resolve_origin),  # noqa: B008
    ) -> ArtifactResult:
        """Read owned artifact metadata and its current link; does not return file contents."""
        artifact = await manager.get(artifact_id, await scope.owner())
        return await result(artifact, origin)

    @server.tool(name="artifact_list", annotations={"readOnlyHint": True})
    @artifact_tool_errors()
    async def list_artifacts(
        cursor: str | None = None,
        limit: Annotated[int, Field(ge=1, le=100)] = 20,
        scope: OctomateSession = Depends(resolve_session),  # noqa: B008
        origin: AnyHttpUrl = Depends(resolve_origin),  # noqa: B008
    ) -> Page[ArtifactResult]:
        """List owned artifacts. Follow next_cursor while has_more is true."""
        page = await manager.list(await scope.owner(), cursor=cursor, limit=limit)
        async with TaskGroup() as tasks:
            results = [
                tasks.create_task(result(artifact, origin)) for artifact in page.items
            ]
        return Page[ArtifactResult](
            items=tuple(task.result() for task in results),
            total=page.total,
            next_cursor=page.next_cursor,
            has_more=page.has_more,
        )

    @server.tool(name="artifact_search", annotations={"readOnlyHint": True})
    @artifact_tool_errors()
    async def search(
        query: Annotated[
            str,
            Field(
                min_length=1,
                pattern=r"\S",
                description="Literal substring of title, artifact kind, or uploaded file/HTML filename or MIME type.",
            ),
        ],
        cursor: str | None = None,
        limit: Annotated[int, Field(ge=1, le=100)] = 20,
        scope: OctomateSession = Depends(resolve_session),  # noqa: B008
        origin: AnyHttpUrl = Depends(resolve_origin),  # noqa: B008
    ) -> Page[ArtifactResult]:
        """Search the owner's artifact metadata case-insensitively.

        Does not search file contents or saved MCP arguments/results. Repeat query
        with next_cursor while has_more is true.
        """
        page = await manager.list(
            await scope.owner(), query=query, cursor=cursor, limit=limit
        )
        async with TaskGroup() as tasks:
            results = [
                tasks.create_task(result(artifact, origin)) for artifact in page.items
            ]
        return Page[ArtifactResult](
            items=tuple(task.result() for task in results),
            total=page.total,
            next_cursor=page.next_cursor,
            has_more=page.has_more,
        )

    @server.tool(
        name="artifact_update",
        annotations={"destructiveHint": True, "idempotentHint": False},
    )
    @artifact_tool_errors()
    async def update(
        artifact_id: Annotated[
            UUID7, WithJsonSchema({"type": "string", "format": "uuid"})
        ],
        title: Annotated[str | None, Field(min_length=1)] = None,
        file: ArtifactUpload | None = None,
        scope: OctomateSession = Depends(resolve_session),  # noqa: B008
        origin: AnyHttpUrl = Depends(resolve_origin),  # noqa: B008
    ) -> ArtifactResult:
        """Rename or replace an owned artifact. Omit title or file to preserve it.

        HTML replacements must stay HTML; MCP App content cannot be replaced.
        Artifact identity stays stable; a replaced file receives a new download URL.
        """
        with (
            artifact_upload(file, manager.files.attachments)
            if file is not None
            else nullcontext() as uploaded
        ):
            artifact = await manager.update(
                artifact_id, await scope.owner(), title=title, file=uploaded
            )
        return await result(artifact, origin)

    @server.tool(name="artifact_delete", annotations={"destructiveHint": True})
    @artifact_tool_errors()
    async def delete(
        artifact_id: Annotated[
            UUID7, WithJsonSchema({"type": "string", "format": "uuid"})
        ],
        scope: OctomateSession = Depends(resolve_session),  # noqa: B008
    ) -> None:
        """Delete an owned artifact and its uploaded content. Existing ledger references prevent deletion."""
        await manager.delete(artifact_id, await scope.owner())

    return server


class ArtifactMcpMiddleware(Middleware):
    """Bind standard MCP operations to an owned artifact's original installation.

    Clients send `X-Octomate-Artifact` on the existing MCP endpoint. Its bearer
    still requires MCP scope and the endpoint's OAuth audience. FastMCP owns
    protocol handling and proxy execution; no agent or conversation is needed.
    """

    def __init__(self, artifacts: ArtifactManager) -> None:
        self.artifacts: ArtifactManager = artifacts

    @property
    def artifact_id(self) -> UUID7 | None:
        value = get_http_headers().get(ARTIFACT_HEADER.lower())
        if value is None:
            return None
        try:
            return ARTIFACT_ID.validate_python(value)
        except ValidationError as error:
            raise MCPError(-32602, "Invalid artifact identifier") from error

    async def provide(self) -> ProxyProvider:
        access = get_access_token()
        artifact_id = self.artifact_id
        if artifact_id is None or access is None or access.subject is None:
            raise ArtifactUnavailable("Artifact authorization required")
        context = get_context()
        request = context.request_context
        capabilities = context.session.client_capabilities
        ui = (
            (capabilities.extensions or {}).get(UI_EXTENSION_ID, {})
            if capabilities
            else {}
        )
        mime_types = ui.get("mimeTypes")
        return await self.artifacts.provide_app(
            artifact_id,
            access.subject,
            mode="legacy"
            if request is None
            or request.protocol_version in HANDSHAKE_PROTOCOL_VERSIONS
            else "auto",
            supports_mcp_apps=isinstance(mime_types, list)
            and UI_MIME_TYPE in mime_types,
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
        for tool in await (await self.provide()).list_tools():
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
        provider = await self.provide()
        params = context.message
        version = get_fastmcp_metadata(params.meta).get("version")
        constraint = VersionSpec(eq=version) if isinstance(version, str) else None
        match parse_hashed_backend_name(params.name):
            case None:
                tool = await provider.get_tool(params.name, version=constraint)
            case (identity, name):
                tool = await provider.get_tool_by_hash(identity, name)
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
        return await (await self.provide()).list_resources()

    async def on_list_resource_templates(
        self,
        context: MiddlewareContext[ListResourceTemplatesRequest],
        call_next: CallNext[ListResourceTemplatesRequest, Sequence[ResourceTemplate]],
    ) -> Sequence[ResourceTemplate]:
        if self.artifact_id is None:
            return await call_next(context)
        return await (await self.provide()).list_resource_templates()

    async def on_read_resource(
        self,
        context: MiddlewareContext[ReadResourceRequestParams],
        call_next: CallNext[ReadResourceRequestParams, ResourceResult],
    ) -> ResourceResult:
        if self.artifact_id is None:
            return await call_next(context)
        provider = await self.provide()
        resource = ProxyResource.from_mcp_resource(
            provider.client_factory,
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
        return await (await self.provide()).list_prompts()

    async def on_get_prompt(
        self,
        context: MiddlewareContext[GetPromptRequestParams],
        call_next: CallNext[GetPromptRequestParams, PromptResult],
    ) -> PromptResult:
        if self.artifact_id is None:
            return await call_next(context)
        prompt = await (await self.provide()).get_prompt(context.message.name)
        if not isinstance(prompt, ProxyPrompt):
            raise MCPError(-32602, "MCP app prompt unavailable")
        return await prompt.render(context.message.arguments or {})
