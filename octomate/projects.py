"""Owner-bound project management, independent of any channel tentacle."""

from typing import Annotated

from arcanus import Create, Page, Update
from fastapi import APIRouter, Depends, HTTPException, Query, Security
from pydantic import UUID7, BaseModel
from sqlalchemy.exc import IntegrityError

from octomate.auth import current_user
from octomate.dependencies import project_manager
from octomate.managers.project import ProjectManager
from octomate.schemas.project import (
    Project,
    ProjectInfo,
    ProjectMetadata,
    ProjectPromotion,
)
from octomate.schemas.user import User

project_router = APIRouter(prefix="/api/projects", tags=["projects"])


@project_router.get("", response_model=Page[ProjectInfo])
async def list_projects(
    user: Annotated[User, Security(current_user, scopes=["api:read"])],
    manager: Annotated[ProjectManager, Depends(project_manager)],
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    enabled: bool | None = None,
    query: str = "",
) -> Page[Project]:
    """Page owned projects; omit enabled to include both active and archived entries."""
    try:
        return await manager.list(
            user.id, cursor=cursor, limit=limit, enabled=enabled, query=query
        )
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


@project_router.get("/{project_id}", response_model=ProjectInfo)
async def get_project(
    project_id: UUID7,
    user: Annotated[User, Security(current_user, scopes=["api:read"])],
    manager: Annotated[ProjectManager, Depends(project_manager)],
) -> Project:
    project = await manager.get(user.id, project_id=project_id)
    if project is None:
        raise HTTPException(404, "Project not found")
    return project


@project_router.post("", status_code=201, response_model=ProjectInfo)
async def create_project(
    body: Annotated[BaseModel, Create(ProjectMetadata)],
    user: Annotated[User, Security(current_user, scopes=["api:write"])],
    manager: Annotated[ProjectManager, Depends(project_manager)],
) -> Project:
    try:
        return await manager.create(user.id, **body.model_dump())
    except FileNotFoundError as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except IntegrityError as error:
        raise HTTPException(409, "Project name or volume is already in use") from error


@project_router.patch("/{project_id}", response_model=ProjectInfo)
async def update_project(
    project_id: UUID7,
    body: Annotated[BaseModel, Update(Project)],
    user: Annotated[User, Security(current_user, scopes=["api:write"])],
    manager: Annotated[ProjectManager, Depends(project_manager)],
) -> Project:
    """Disabling archives the project and its threads. Restoring retains their status."""
    try:
        return await manager.update(user.id, project_id, body)
    except FileNotFoundError as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except IntegrityError as error:
        raise HTTPException(409, "Project name or volume is already in use") from error


@project_router.post(
    "/{project_id}/archive-threads", status_code=204, response_model=None
)
async def archive_project_threads(
    project_id: UUID7,
    user: Annotated[User, Security(current_user, scopes=["api:write"])],
    manager: Annotated[ProjectManager, Depends(project_manager)],
) -> None:
    """Archive threads filed under an owned project while keeping it available."""
    try:
        await manager.archive_threads(user.id, project_id)
    except FileNotFoundError as error:
        raise HTTPException(404, str(error)) from error


@project_router.delete("/{project_id}", status_code=204, response_model=None)
async def delete_project(
    project_id: UUID7,
    user: Annotated[User, Security(current_user, scopes=["api:write"])],
    manager: Annotated[ProjectManager, Depends(project_manager)],
) -> None:
    """Permanently delete an archived project, its volume row, and managed files."""
    try:
        await manager.delete(user.id, project_id)
    except FileNotFoundError as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(409, str(error)) from error


@project_router.post("/promote", status_code=201, response_model=ProjectInfo)
async def promote_project(
    body: Annotated[BaseModel, Create(ProjectPromotion)],
    user: Annotated[User, Security(current_user, scopes=["api:write"])],
    manager: Annotated[ProjectManager, Depends(project_manager)],
) -> Project:
    """Retain an active temporary volume in place, without changing thread attribution."""
    try:
        return await manager.promote(user.id, **body.model_dump())
    except FileNotFoundError as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except IntegrityError as error:
        raise HTTPException(409, "Project name or volume is already in use") from error
