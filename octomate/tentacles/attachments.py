"""Bounded reads of inbound channel attachments and their optional previews."""

from __future__ import annotations

import logging
import mimetypes
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from email.message import Message
from io import SEEK_END, BytesIO
from typing import TYPE_CHECKING

import httpx2
from anyio import to_thread
from fastapi import UploadFile
from starlette.datastructures import Headers

from octomate.managers.files import thumbnail_media_type
from octomate.schemas.segments import FileData

if TYPE_CHECKING:
    from octomate.tentacles.channel import ChannelInk

logger = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class AttachmentReader[MessageT]:
    """Read a message's files and previews under the same per-file limit."""

    ink: ChannelInk[MessageT]
    message_id: str
    max_file_size: int

    @asynccontextmanager
    async def open(self, resource: FileData) -> AsyncGenerator[UploadFile | None]:
        """Yield a measured upload, or None if the attachment exceeds the limit."""
        if resource.size > self.max_file_size:
            yield None
            return
        download = await self.ink.download_file(resource, self.message_id)
        if isinstance(download, UploadFile):
            try:
                size = await to_thread.run_sync(download.file.seek, 0, SEEK_END)
                yield download if size <= self.max_file_size else None
            finally:
                await download.close()
            return

        data = BytesIO()
        async with download as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                if data.tell() + len(chunk) > self.max_file_size:
                    yield None
                    return
                data.write(chunk)
        with data:
            data.seek(0)
            filename = None
            if disposition := response.headers.get("content-disposition"):
                headers = Message()
                headers["Content-Disposition"] = disposition
                filename = headers.get_filename()
            name = (
                resource.name
                or filename
                or response.url.path.rsplit("/", 1)[-1]
                or resource.file
            )
            media_type = (
                resource.media_type
                or response.headers.get("content-type")
                or mimetypes.guess_type(filename or name)[0]
                or "application/octet-stream"
            )
            yield UploadFile(
                data,
                filename=name,
                headers=Headers({"content-type": media_type}),
            )

    async def preview(self, resource: FileData, original: UploadFile) -> bytes | None:
        if not thumbnail_media_type(original):
            return None
        preview = self.ink.thumbnail_resource(resource)
        if preview is None:
            return None
        try:
            async with self.open(preview) as upload:
                if upload is None:
                    return None
                await upload.seek(0)
                return await upload.read()
        except (httpx2.HTTPError, httpx2.InvalidURL):
            logger.warning("Could not download preview for message %s", self.message_id)
            return None
