"""Owner-scoped file uploads, metadata and content, independent of channel tentacles."""

from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Response, Security, UploadFile
from pydantic import UUID7, ValidationError

from octomate.auth import current_user
from octomate.dependencies import file_manager
from octomate.managers.files import FileManager
from octomate.schemas.files import File, FileVariant
from octomate.schemas.user import User

file_router = APIRouter(prefix="/api/files", tags=["files"])


@file_router.post("", status_code=201, response_model=File)
async def upload_file(
    file: UploadFile,
    user: Annotated[User, Security(current_user, scopes=["api:write"])],
    manager: Annotated[FileManager, Depends(file_manager)],
) -> FileVariant:
    """Store an attachment for the caller; the returned ID does not grant access."""
    try:
        return await manager.write(file, owner_id=user.id)
    except ValidationError as error:
        raise HTTPException(422, str(error)) from error


@file_router.get("/{file_id}", response_model=File)
async def get_file(
    file_id: UUID7,
    user: Annotated[User, Security(current_user, scopes=["api:read"])],
    manager: Annotated[FileManager, Depends(file_manager)],
) -> FileVariant:
    """Return metadata only for a file belonging to the authenticated owner."""
    try:
        return await manager.get(file_id, owner_id=user.id)
    except FileNotFoundError as error:
        raise HTTPException(404, "File not found") from error


@file_router.get("/{file_id}/content")
async def read_file(
    file_id: UUID7,
    user: Annotated[User, Security(current_user, scopes=["api:read"])],
    manager: Annotated[FileManager, Depends(file_manager)],
) -> Response:
    """Serve the owner's stored bytes through OpenDAL without a local file path."""
    try:
        stored = await manager.get(file_id, owner_id=user.id)
        content = await manager.read(file_id, owner_id=user.id)
    except FileNotFoundError as error:
        raise HTTPException(404, "File not found") from error
    return Response(
        content=content,
        media_type=stored.media_type,
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(stored.name, safe='')}",
        },
    )
