"""Project management and discovery for the authenticated MCP caller."""

from collections.abc import Awaitable, Callable
from typing import Annotated

from arcanus import Create, Page, Update
from fastmcp import FastMCP
from fastmcp.dependencies import Depends
from fastmcp.exceptions import ToolError
from fastmcp.server.transforms import Namespace
from pydantic import UUID7, BaseModel, Field, WithJsonSchema
from sqlalchemy.exc import IntegrityError

from octomate.managers.gateway import OctomateSession
from octomate.managers.project import ProjectManager
from octomate.managers.volumes import VolumeManager
from octomate.schemas.project import ProjectMetadata, ProjectSummary

PROJECTS_NAMESPACE = "projects"

type UUIDInput = Annotated[UUID7, WithJsonSchema({"type": "string", "format": "uuid"})]


def project_instructions() -> str:
    return (
        "Use projects_list to discover available projects; copy a project's name into "
        "Gateway summon or teleport to select it. projects_create allocates an empty "
        "persistent volume. Git initialization, clone, commits and remotes are up to "
        "you inside the selected habitat. projects_update changes the name or description. "
        "projects_promote keeps an active temporary workspace as a named project "
        "in place, without moving files or changing the current thread's project binding."
    )


def projects_mcp(
    resolve_session: Callable[[], Awaitable[OctomateSession]],
    *,
    projects: ProjectManager,
    volumes: VolumeManager,
) -> FastMCP:
    server = FastMCP(
        PROJECTS_NAMESPACE,
        instructions=project_instructions(),
        transforms=[Namespace(PROJECTS_NAMESPACE)],
    )

    @server.tool(name="list", annotations={"readOnlyHint": True})
    async def list_projects(
        cursor: str | None = None,
        limit: Annotated[int, Field(ge=1, le=100)] = 20,
        query: str = "",
        # FastMCP resolves the verified session independently for each call.
        scope: OctomateSession = Depends(resolve_session),  # noqa: B008
    ) -> Page[ProjectSummary]:
        """Search the owner's available projects.

        Follow next_cursor while has_more is true. Names select projects in Gateway.
        """
        try:
            page = await projects.list(
                scope.owner_id, cursor=cursor, limit=limit, enabled=True, query=query
            )
        except ValueError as error:
            raise ToolError(str(error)) from error
        return Page[ProjectSummary].model_validate(page, from_attributes=True)

    @server.tool(name="get", annotations={"readOnlyHint": True})
    async def get_project(
        project_id: UUIDInput,
        scope: OctomateSession = Depends(resolve_session),  # noqa: B008
    ) -> ProjectSummary:
        """Read one available project owned by the caller."""
        project = await projects.get(
            scope.owner_id, project_id=project_id, enabled=True
        )
        if project is None:
            raise ToolError("Project not found")
        return ProjectSummary.model_validate(project)

    @server.tool(name="create", annotations={"destructiveHint": False})
    async def create_project(
        body: Annotated[BaseModel, Create(ProjectMetadata)],
        scope: OctomateSession = Depends(resolve_session),  # noqa: B008
    ) -> ProjectSummary:
        """Create a named empty persistent volume; does not initialize or clone Git."""
        try:
            project = await projects.create(scope.owner_id, **body.model_dump())
        except (FileNotFoundError, ValueError) as error:
            raise ToolError(str(error)) from error
        except IntegrityError as error:
            raise ToolError("Project name or volume is already in use") from error
        return ProjectSummary.model_validate(project)

    @server.tool(
        name="update", annotations={"destructiveHint": False, "idempotentHint": True}
    )
    async def update_project(
        project_id: UUIDInput,
        body: Annotated[BaseModel, Update(ProjectMetadata)],
        scope: OctomateSession = Depends(resolve_session),  # noqa: B008
    ) -> ProjectSummary:
        """Update the project's name or description.

        Omit a field to preserve it. description=null clears the description.
        """
        try:
            project = await projects.update(
                scope.owner_id, project_id, body, enabled=True
            )
        except (FileNotFoundError, ValueError) as error:
            raise ToolError(str(error)) from error
        except IntegrityError as error:
            raise ToolError("Project name or volume is already in use") from error
        return ProjectSummary.model_validate(project)

    @server.tool(name="promote", annotations={"destructiveHint": False})
    async def promote_project(
        body: Annotated[BaseModel, Create(ProjectMetadata)],
        volume_id: UUIDInput | None = None,
        scope: OctomateSession = Depends(resolve_session),  # noqa: B008
    ) -> ProjectSummary:
        """Name and retain an active temporary volume in place.

        Omit volume_id to use the current conversation's temporary workspace.
        Files and path remain unchanged; this does not bind or move the conversation.
        """
        if volume_id is None:
            if scope.thread_id is None:
                raise ToolError("Promotion requires a current thread or volume_id")
            volume = await volumes.get(
                scope.owner_id, thread_id=scope.thread_id, usage="tree"
            )
            if volume is None:
                raise ToolError("Volume not found")
            volume_id = volume.id
        try:
            project = await projects.promote(
                scope.owner_id, volume_id, **body.model_dump()
            )
        except (FileNotFoundError, ValueError) as error:
            raise ToolError(str(error)) from error
        except IntegrityError as error:
            raise ToolError("Project name or volume is already in use") from error
        return ProjectSummary.model_validate(project)

    return server
