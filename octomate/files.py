"""Owner-scoped file uploads, metadata and content, independent of channel tentacles."""

import mimetypes
from collections.abc import AsyncIterator
from io import BytesIO
from pathlib import PurePosixPath
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Response, Security, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import UUID7, NonNegativeInt, ValidationError
from starlette.datastructures import Headers

from octomate.auth import current_user
from octomate.database import async_session
from octomate.dependencies import agent_habitat_managers, file_manager, thread_manager
from octomate.habitat.base import HabitatError
from octomate.managers.files import FileManager, upload_media_type
from octomate.managers.habitat import HabitatManager
from octomate.managers.thread import ThreadManager
from octomate.schemas.files import File, FileVariant, OutboundAttachment
from octomate.schemas.segments import FileSegment, HabitatFileData
from octomate.schemas.thread import ThreadMessage
from octomate.schemas.user import User
from octomate.thumbnails import thumbnail as prepare_thumbnail

file_router = APIRouter(prefix="/api/files", tags=["files"])


async def live_attachment(
    message_id: UUID7,
    index: NonNegativeInt,
    user: Annotated[User, Security(current_user, scopes=["api:read"])],
    threads: Annotated[ThreadManager, Depends(thread_manager)],
    habitats: Annotated[dict[str, HabitatManager], Depends(agent_habitat_managers)],
) -> AsyncIterator[OutboundAttachment]:
    """Keep the source workspace mounted through the last response chunk."""
    async with async_session() as session:
        message = await session.get(ThreadMessage, message_id)
        if (
            message is None
            or message.direction != "outbound"
            or not message.agent_tentacle_id
            or index >= len(message.segments)
        ):
            raise HTTPException(404, "Attachment not found")
        segment = message.segments[index]
        if not isinstance(segment, FileSegment) or not isinstance(
            segment.data, HabitatFileData
        ):
            raise HTTPException(404, "Attachment not found")
        source = segment.data
        manager = habitats.get(message.agent_tentacle_id)
    thread = await threads.get(source.thread_id, with_messages=False, user_id=user.id)
    if thread is None or thread.owner_id != user.id:
        raise HTTPException(404, "Attachment not found")
    if manager is None:
        raise HTTPException(409, "The source agent is unavailable")
    try:
        async with (
            manager.connect(thread, user.id) as (workspace, habitat),
            threads.files.live(source, workspace=workspace, habitat=habitat) as chunks,
        ):
            name = source.relative_path.name
            yield OutboundAttachment(
                name=name,
                media_type=mimetypes.guess_type(name)[0] or "application/octet-stream",
                chunks=chunks,
            )
    except (FileNotFoundError, PermissionError, IsADirectoryError) as error:
        raise HTTPException(404, "Attachment not found") from error
    except HabitatError as error:
        raise HTTPException(409, "The source workspace is unavailable") from error


@file_router.get("/messages/{message_id}/{index}/content")
async def read_live_attachment(
    attachment: Annotated[OutboundAttachment, Depends(live_attachment)],
) -> StreamingResponse:
    """Download the current version of a file sent from the owner's workspace."""
    return StreamingResponse(
        attachment.chunks,
        media_type=attachment.media_type,
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(attachment.name, safe='')}",
        },
    )


@file_router.post("", status_code=201, response_model=File)
async def upload_file(
    file: UploadFile,
    user: Annotated[User, Security(current_user, scopes=["api:write"])],
    manager: Annotated[FileManager, Depends(file_manager)],
    thumbnail: UploadFile | None = None,
) -> FileVariant:
    """Store an owned attachment with a supplied or generated WebP thumbnail."""
    media_type = upload_media_type(file)
    try:
        if not file.filename or not (
            media_type.startswith(("image/", "video/"))
            or media_type == "application/pdf"
        ):
            return await manager.write(file, owner_id=user.id)
        data = await file.read()
        image = await prepare_thumbnail(
            data, media_type, preview=await thumbnail.read() if thumbnail else None
        )
        with BytesIO(data) as source:
            original = UploadFile(source, filename=file.filename, headers=file.headers)
            if image is None:
                return await manager.write(original, owner_id=user.id)
            with BytesIO(image) as preview:
                prepared = UploadFile(
                    preview,
                    filename=f"{PurePosixPath(file.filename).stem}.webp",
                    headers=Headers({"content-type": "image/webp"}),
                )
                return await manager.write(
                    original, owner_id=user.id, thumbnail=prepared
                )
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
