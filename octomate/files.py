"""Owner-scoped file uploads, metadata and content, independent of channel tentacles."""

import mimetypes
from collections.abc import AsyncIterator
from typing import Annotated, TypedDict
from urllib.parse import quote

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Request,
    Security,
    UploadFile,
)
from fastapi.responses import Response, StreamingResponse
from pydantic import UUID7, BaseModel, NonNegativeInt, ValidationError
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import parse_options_header
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.types import Receive, Scope, Send

from octomate.auth import current_user
from octomate.database import async_session
from octomate.dependencies import agent_habitat_managers, file_manager, thread_manager
from octomate.habitat.base import HabitatError
from octomate.managers.files import FileLimitExceeded, FileManager, thumbnail_media_type
from octomate.managers.habitat import HabitatManager
from octomate.managers.thread import ThreadManager
from octomate.schemas.files import File, FileVariant, OutboundAttachment
from octomate.schemas.segments import FileSegment, HabitatFileData
from octomate.schemas.thread import ThreadMessage
from octomate.schemas.user import User

file_router = APIRouter(prefix="/api/files", tags=["files"])


class StoredFileResponse(Response):
    """Keep the storage reader open for the duration of the response."""

    manager: FileManager
    file_id: UUID7
    owner_id: UUID7

    def __init__(
        self, manager: FileManager, file_id: UUID7, *, owner_id: UUID7
    ) -> None:
        super().__init__()
        self.manager = manager
        self.file_id = file_id
        self.owner_id = owner_id

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        response = None
        try:
            async with self.manager.stored(self.file_id, owner_id=self.owner_id) as (
                stored,
                chunks,
            ):
                response = StreamingResponse(
                    chunks,
                    media_type=stored.media_type,
                    headers={
                        "Content-Length": str(stored.size),
                        "Cache-Control": "no-store",
                        "X-Content-Type-Options": "nosniff",
                        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(stored.name, safe='')}",
                    },
                    background=self.background,
                )
                await response(scope, receive, send)
        except FileNotFoundError as error:
            if response is not None:
                raise
            raise HTTPException(404, "File not found") from error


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


class UploadLimits(TypedDict):
    max_files_per_message: int
    max_file_size: int


class AttachmentUpload(BaseModel):
    file: UploadFile
    thumbnail: UploadFile | None = None


class AttachmentParser(MultiPartParser):
    """Count file bytes before Starlette queues them for the temporary file."""

    max_file_size: int
    size: int = 0
    finished: bool = False

    def __init__(self, request: Request, max_file_size: int) -> None:
        self.max_file_size = max_file_size
        super().__init__(request.headers, request.stream(), max_files=2)

    def on_part_begin(self) -> None:
        super().on_part_begin()
        self.size = 0

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        if self._current_part.file is not None:
            self.size += end - start
            if self.size > self.max_file_size:
                raise FileLimitExceeded("File exceeds the upload limit")
        super().on_part_data(data, start, end)

    def on_end(self) -> None:
        self.finished = True

    def close(self) -> None:
        """Also close incomplete parts on disconnect or cancellation."""
        for source in self._files_to_close_on_error:
            source.close()


async def attachment_upload(
    request: Request,
    manager: Annotated[FileManager, Depends(file_manager)],
    content_type: Annotated[str, Header(include_in_schema=False)] = "",
) -> AsyncIterator[AttachmentUpload]:
    """Parse after authentication so rejected requests never spool files."""
    if parse_options_header(content_type)[0].lower() != b"multipart/form-data":
        raise HTTPException(415, "Expected multipart/form-data")
    parser = AttachmentParser(request, manager.attachments.max_file_size)
    try:
        form = await parser.parse()
        if not parser.finished:
            raise HTTPException(400, "Incomplete multipart upload")
        yield AttachmentUpload.model_validate(form)
    except FileLimitExceeded as error:
        raise HTTPException(413, str(error)) from error
    except ValidationError as error:
        raise HTTPException(422, str(error)) from error
    except (MultiPartException, MultipartParseError) as error:
        raise HTTPException(400, "Invalid multipart upload") from error
    finally:
        parser.close()


@file_router.post(
    "",
    status_code=201,
    response_model=File,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {"schema": AttachmentUpload.model_json_schema()}
            },
        }
    },
)
async def upload_file(
    user: Annotated[User, Security(current_user, scopes=["api:write"])],
    manager: Annotated[FileManager, Depends(file_manager)],
    upload: Annotated[AttachmentUpload, Depends(attachment_upload, scope="function")],
) -> FileVariant:
    """Store an owned attachment with a supplied or generated WebP thumbnail."""
    preview = None
    if upload.thumbnail is not None and thumbnail_media_type(upload.file):
        preview = await upload.thumbnail.read()
    return await manager.store_attachment(
        upload.file, owner_id=user.id, preview=preview
    )


@file_router.get("/limits", dependencies=[Security(current_user, scopes=["api:read"])])
async def upload_limits(
    manager: Annotated[FileManager, Depends(file_manager)],
) -> UploadLimits:
    """Return the limits a composer can check before uploading files."""
    return {
        "max_files_per_message": manager.attachments.max_files_per_message,
        "max_file_size": manager.attachments.max_file_size,
    }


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
) -> StoredFileResponse:
    """Serve the owner's stored bytes through OpenDAL without a local file path."""
    return StoredFileResponse(manager, file_id, owner_id=user.id)
