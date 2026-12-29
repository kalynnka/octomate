"""Tracked files with pluggable content storage."""

from __future__ import annotations

import asyncio
import hashlib
import mimetypes
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Sequence
from compression import zstd
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import cache, partial
from io import BytesIO
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, BinaryIO, TypeGuard

import opendal
from anyio import CancelScope, to_thread
from arcanus.materia.sqlalchemy import AsyncSession, joinedload
from fastapi import UploadFile
from octomate_protocol.config import data_root
from octomate_protocol.visualizations import HtmlReference, HtmlSnapshot
from pydantic_ai import AgentRunResultEvent
from sqlalchemy import (
    ColumnElement,
    and_,
    func,
    or_,
    select,
    text,
    true,
    union,
    union_all,
)
from starlette.datastructures import Headers
from uuid_utils.compat import uuid7

from octomate.config.file import FileConfig
from octomate.database import async_session
from octomate.events import ResultSegmentEvent
from octomate.habitat import HabitatError
from octomate.managers.base import Locks, Manager
from octomate.managers.invocation import Interruption, Invocation, RunInterrupted
from octomate.schemas.artifacts import FileArtifact, HtmlArtifact, McpAppArtifact
from octomate.schemas.conversation import Conversation
from octomate.schemas.files import (
    MAX_FILENAME_BYTES,
    File,
    FileVariant,
    FileVariantAdapter,
    InlineAttachment,
    MaterializedFile,
    OutboundAttachment,
    Webp,
    validate_writable_filename,
)
from octomate.schemas.messages import ModelMessage
from octomate.schemas.segments import (
    FileData,
    FileSegment,
    HabitatFileData,
    MessageSegment,
    Segment,
    StoredFileData,
    TextSegment,
    replace_attachments_with_limit_notice,
)
from octomate.schemas.skills import Skill
from octomate.schemas.thread import ThreadMessage
from octomate.schemas.workspaces import Workspace
from octomate.thumbnails import thumbnail
from octomate.types.files import (
    MEDIA_HEADER_SIZE,
    AsyncFileStream,
    FileProviderName,
    detect_media_type,
)
from octomate.utils import complete_on_cancel

if TYPE_CHECKING:
    from octomate.managers.workspaces import WorkspaceManager
    from octomate.tentacles.stream import ReactStreamEvent

CHUNK_SIZE = 512 * 1024
FRAME_WINDOW_LOG = 23  # 8 MiB for repeated images in transcript history.
FRAME_SIZE = 1 << FRAME_WINDOW_LOG
frame_options: dict[int, int] = {
    zstd.CompressionParameter.compression_level: 3,
    zstd.CompressionParameter.window_log: FRAME_WINDOW_LOG,
    zstd.CompressionParameter.enable_long_distance_matching: 1,
}
compress_frame = partial(zstd.compress, options=frame_options)


@cache
def unreferenced_file(*, include_transcripts: bool) -> ColumnElement[bool]:
    """Protect retained references, optionally releasing current transcript links."""
    message_segments = func.json_each(ThreadMessage["segments"]).table_valued("value")
    message_attachments = func.json_each(
        ModelMessage["metadata"], "$.attachment_ids"
    ).table_valued("value")
    json_file_ids = union_all(
        select(func.json_extract(McpAppArtifact["source"], "$.file_id").label("id")),
        select(func.json_extract(message_segments.c.value, "$.data.file_id"))
        .select_from(ThreadMessage)
        .join(message_segments, true()),
        select(message_attachments.c.value)
        .select_from(ModelMessage)
        .join(message_attachments, true()),
    ).subquery()
    skill_links, skill_files = Skill["files"].attr
    thumbnail_ids = select(File["thumbnail_id"]).where(
        File["thumbnail_id"].is_not(None)
    )
    transcript_ids = select(Conversation["transcript_file_id"]).where(
        Conversation["transcript_file_id"].is_not(None)
    )
    retained = union(
        select(FileArtifact["file_id"].label("id")),
        select(HtmlArtifact["file_id"]),
        select(File["id"]).select_from(Skill).join(skill_links).join(skill_files),
        # SQLite stores UUID columns as hex, while JSON includes hyphens.
        select(func.lower(func.replace(json_file_ids.c.id, "-", ""))),
        thumbnail_ids.group_by(File["thumbnail_id"]).having(func.count() > 1),
    ).cte("retained")
    retained_file_ids = select(retained.c.id).where(retained.c.id.is_not(None))
    return and_(
        true() if include_transcripts else File["id"].not_in(transcript_ids),
        File["id"].not_in(thumbnail_ids),
        File["id"].not_in(retained_file_ids),
        or_(
            File["thumbnail_id"].is_(None),
            and_(
                File["thumbnail_id"].not_in(retained_file_ids),
                File["thumbnail_id"].not_in(transcript_ids),
            ),
        ),
    )


def upload_media_type(file: UploadFile) -> str:
    """Prefer the supplied MIME type and infer it from the name only when absent."""
    media_type = (
        file.content_type
        or mimetypes.guess_type(file.filename or "")[0]
        or "application/octet-stream"
    )
    return media_type.partition(";")[0].strip().lower()


def thumbnail_media_type(file: UploadFile) -> str | None:
    media_type = upload_media_type(file)
    if media_type.startswith(("image/", "video/")) or media_type == "application/pdf":
        return media_type
    return None


async def upload_chunks(file: UploadFile) -> AsyncGenerator[bytes]:
    await file.seek(0)
    while chunk := await file.read(CHUNK_SIZE):
        yield chunk


async def transcript_frames(chunks: AsyncIterator[bytes]) -> AsyncGenerator[bytes]:
    """Group upload or snapshot chunks into independently decodable frames."""
    frame = BytesIO()
    async for chunk in chunks:
        remaining = FRAME_SIZE - frame.tell()
        frame.write(chunk[:remaining])
        if frame.tell() == FRAME_SIZE:
            yield frame.getvalue()
            frame = BytesIO()
            frame.write(chunk[remaining:])
    if frame.tell():
        yield frame.getvalue()


async def decompress_frames(
    chunks: AsyncIterator[bytes], *, expected_size: int, end: int | None = None
) -> AsyncGenerator[bytes]:
    """Decode concatenated frames across arbitrary storage read boundaries."""
    if end == 0 and expected_size:
        return
    decoder = None
    received = 0
    async for data in chunks:
        while data or (decoder is not None and not decoder.needs_input):
            if decoder is None:
                decoder = zstd.ZstdDecompressor()
            chunk = decoder.decompress(data, CHUNK_SIZE)
            if received + len(chunk) > expected_size:
                raise ValueError("Decompressed content exceeds file size")
            if end is not None and end < expected_size and received + len(chunk) >= end:
                yield chunk[: end - received]
                return
            if chunk:
                yield chunk
                received += len(chunk)
            data = decoder.unused_data
            if decoder.eof:
                decoder = None
    if received != expected_size or decoder is not None:
        raise ValueError("Decompressed content size differs from file metadata")


async def prefetch(
    stream: AsyncFileStream,
    *,
    expected_size: int,
) -> AsyncGenerator[bytes]:
    """Read one chunk ahead while the consumer sends the current chunk."""
    received = 0
    pending = asyncio.ensure_future(stream.read(CHUNK_SIZE))
    try:
        while chunk := await pending:
            received += len(chunk)
            if received > expected_size:
                raise ValueError("Content size differs from file metadata")
            pending = asyncio.ensure_future(stream.read(CHUNK_SIZE))
            yield chunk
        if received != expected_size:
            raise ValueError("Content size differs from file metadata")
    finally:
        pending.cancel()
        with CancelScope(shield=True):
            await asyncio.gather(pending, return_exceptions=True)


async def interruptible(
    chunks: AsyncIterator[bytes], interruption: Interruption
) -> AsyncGenerator[bytes]:
    """Check for a run stop before waiting for a chunk and after the read settles."""
    while True:
        interruption.check()
        chunk = await anext(chunks, None)
        interruption.check()
        if chunk is None:
            return
        yield chunk


def is_segment_result[OutputT](
    event: ReactStreamEvent[OutputT],
) -> TypeGuard[AgentRunResultEvent[Sequence[MessageSegment]]]:
    if not isinstance(event, AgentRunResultEvent):
        return False
    output = event.result.output
    return (
        isinstance(output, Sequence)
        and not isinstance(output, str)
        and all(isinstance(segment, Segment) for segment in output)
    )


class FileLimitExceeded(ValueError):
    """An upload exceeds a configured attachment limit."""


class FileOffsetConflict(ValueError):
    """An append starts at an offset that no longer matches the stored file."""

    size: int  # Retained byte count checked under the file lock.

    def __init__(self, size: int) -> None:
        super().__init__("Append offset does not match the stored file size")
        self.size = size


@dataclass
class FileManager(Manager, Locks[uuid.UUID]):
    """Keep file metadata in the database and contents in the injected OpenDAL operator.

    Every write gets a fresh ID. Identical uploads can share content within one
    owner and provider. Append separates shared content before changing it.
    Callers supply the authenticated owner's ID, never an unverified client claim.
    Omitting the owner accesses only unowned service files, not every user's files.

    Storage and database writes are not one transaction. A failed metadata commit
    triggers content deletion; a failed content deletion retains metadata. Process
    interruption or a failed cleanup can leave an orphan, and a failed database
    commit after deletion can leave metadata for missing content. Retrying delete
    can finish that operation. No background reconciliation is performed.

    Append commits the new size after storage succeeds. A failed append or commit
    can leave extra bytes in storage; reads and appends reject a size mismatch.
    """

    provider: FileProviderName = "filesystem"
    storage: opendal.AsyncOperator = field(
        default_factory=lambda: opendal.AsyncOperator(
            "fs", root=str((data_root() / "files").absolute())
        )
    )
    config: FileConfig = field(default_factory=FileConfig)
    workspaces: WorkspaceManager | None = field(default=None, kw_only=True, repr=False)

    def __post_init__(self) -> None:
        if not self.storage.capability().write_with_if_not_exists:
            raise ValueError("File storage must support writes without overwriting")

    def too_many_attachments(self, segments: Sequence[MessageSegment]) -> bool:
        """Count each pending upload and each distinct stored or workspace file."""
        limit = self.config.max_files_per_message
        if len(segments) <= limit:
            return False
        stored: set[uuid.UUID] = set()
        workspace: set[tuple[uuid.UUID, uuid.UUID, PurePosixPath]] = set()
        uploads = 0
        for segment in segments:
            match segment:
                case FileSegment(data=StoredFileData(file_id=file_id)):
                    stored.add(file_id)
                case FileSegment(data=HabitatFileData() as file):
                    workspace.add((file.thread_id, file.volume_id, file.relative_path))
                case FileSegment():
                    uploads += 1
                case _:
                    continue
            if uploads + len(stored) + len(workspace) > limit:
                return True
        return False

    async def validate_attachments(
        self, segments: list[MessageSegment], *, owner_id: uuid.UUID
    ) -> None:
        """Apply the message limit in place and verify ownership of retained uploads."""
        if self.too_many_attachments(segments):
            replace_attachments_with_limit_notice(segments)
            return
        ids = {
            segment.data.file_id
            for segment in segments
            if isinstance(segment, FileSegment)
            and isinstance(segment.data, StoredFileData)
        }
        if not ids:
            return
        async with async_session() as session:
            count = await session.count(
                File,
                expressions=[
                    File["id"].in_(ids),
                    File["provider"] == self.provider,
                    File["owner_id"] == owner_id,
                ],
            )
        if count != len(ids):
            raise ValueError("An attachment is unavailable or belongs to another user")

    async def store_native_html(
        self, snapshots: list[HtmlSnapshot], *, owner_id: uuid.UUID
    ) -> AsyncIterator[tuple[HtmlReference, FileVariant]]:
        """Check one response's snapshots before storing each in display order."""
        if len(snapshots) > self.config.max_files_per_message:
            raise FileLimitExceeded("Too many attachments")
        for snapshot in snapshots.copy():
            with BytesIO(snapshot.html.encode("utf-8")) as source:
                upload = UploadFile(
                    source,
                    filename=snapshot.reference.path.name,
                    headers=Headers({"content-type": "text/html; charset=utf-8"}),
                )
                stored = await self.write(upload, owner_id=owner_id)
            yield snapshot.reference, stored

    async def store_native_attachments(
        self, attachments: list[InlineAttachment[bytes]], *, owner_id: uuid.UUID | None
    ) -> list[FileVariant]:
        """Return stored files in prompt order."""
        if not attachments:
            return []
        if owner_id is None:
            raise ValueError("Native attachments require a registered owner")

        if len(attachments) > self.config.max_files_per_message:
            raise FileLimitExceeded("Too many attachments")

        async def store(attachment: InlineAttachment[bytes]) -> FileVariant:
            with BytesIO(attachment.data) as source:
                upload = UploadFile(
                    source,
                    filename=attachment.name,
                    headers=Headers({"content-type": attachment.media_type}),
                )
                return await self.store_attachment(upload, owner_id=owner_id)

        async with asyncio.TaskGroup() as group:
            uploads = [group.create_task(store(item)) for item in attachments]
        return [task.result() for task in uploads]

    async def store_attachment(
        self,
        attachment: UploadFile,
        *,
        owner_id: uuid.UUID | None,
        preview: bytes | None = None,
    ) -> FileVariant:
        """Store an attachment with a thumbnail derived from the preview or original."""
        filename = attachment.filename
        claimed = thumbnail_media_type(attachment)
        if not filename or not claimed:
            return await self.write(attachment, owner_id=owner_id)
        await attachment.seek(0)
        detected = detect_media_type(await attachment.read(MEDIA_HEADER_SIZE))
        media_type = detected or "application/octet-stream"
        if media_type != claimed:
            attachment = UploadFile(
                attachment.file,
                filename=filename,
                size=attachment.size,
                headers=Headers({"content-type": media_type}),
            )
        original = None
        if detected and self.config.generate_thumbnails:
            await attachment.seek(0)
            original = attachment.file
        if original is None and not preview:
            return await self.write(attachment, owner_id=owner_id)
        image = await thumbnail(original, media_type, preview=preview)
        if image is None:
            return await self.write(attachment, owner_id=owner_id)
        stem = PurePosixPath(filename).stem.encode()
        stem = stem[: MAX_FILENAME_BYTES - len(".webp")]
        with BytesIO(image) as source:
            prepared = UploadFile(
                source,
                filename=f"{stem.decode(errors='ignore')}.webp",
                headers=Headers({"content-type": "image/webp"}),
            )
            return await self.write(attachment, owner_id=owner_id, thumbnail=prepared)

    async def write(
        self,
        file: UploadFile,
        *,
        owner_id: uuid.UUID | None = None,
        thumbnail: UploadFile | None = None,
    ) -> FileVariant:
        """Store a file and link an optional prepared thumbnail in the same transaction."""
        async with (
            self.upload(file, owner_id=owner_id) as stored,
            self.upload(thumbnail, owner_id=owner_id)
            if thumbnail is not None
            else nullcontext() as preview,
            async_session() as session,
        ):
            if preview is not None:
                if not isinstance(preview, Webp):
                    raise ValueError("A file thumbnail must be a WebP image")
                # A small WebP can be its own preview. Keep it readable without the original.
                if preview.sha256 == stored.sha256:
                    preview.sha256 = None
                stored.thumbnail_id = preview.id
            if owner_id is not None:
                stored.expires_at = (
                    stored.created_at + self.config.unreferenced_retention
                )
            await self.persist(session, preview, stored)
            await session.commit()
        return stored

    async def persist(self, session: AsyncSession, *uploads: File | None) -> None:
        """Insert a batch of uploads at the start of the caller's transaction."""
        files = [file for file in uploads if file is not None]
        owned = [file for file in files if file.sha256 is not None]
        if owned:
            if session.get_bind().dialect.name == "sqlite":
                # Reserve the writer before another upload or deletion can change the keys.
                await session.execute(text("BEGIN IMMEDIATE"))
            rows = await session.execute(
                select(File["owner_id"], File["sha256"], func.min(File["key"]))
                .where(
                    File["provider"] == self.provider,
                    File["owner_id"].in_({file.owner_id for file in owned}),
                    File["sha256"].in_({file.sha256 for file in owned}),
                )
                .group_by(File["owner_id"], File["sha256"])
            )
            keys = {(owner, digest): key for owner, digest, key in rows}
            for file in owned:
                key = keys.setdefault((file.owner_id, file.sha256), file.key)
                if key == file.key:
                    continue
                if (await self.storage.stat(key)).content_length != file.size:
                    raise ValueError("Stored content size differs from file metadata")
                await self.storage.delete(file.key)
                file.key = key
        session.add_all(files)
        await session.flush()

    @asynccontextmanager
    async def upload(
        self,
        file: UploadFile,
        *,
        owner_id: uuid.UUID | None = None,
        compress: bool = False,
    ) -> AsyncGenerator[FileVariant]:
        """Upload content for metadata committed in the caller's transaction.

        Call `persist` with the uploaded files and commit before leaving this
        context. Rollback removes only the new object.

        Filename comes from the upload; size is measured from its complete contents.
        An explicit MIME type takes precedence over filename-extension detection.
        Without either a MIME type or a known extension, use generic binary content.
        The filename must have no directories. Unrecognized MIME types use the
        base File metadata; content is not inspected to infer its format. The upload
        is rewound before reading and left open at EOF for its caller to close.
        """
        file_id = uuid7()
        stored = FileVariantAdapter.validate_python(
            {
                "id": file_id,
                "owner_id": owner_id,
                "name": file.filename,
                "media_type": upload_media_type(file),
                "size": 0,
                "compressed_size": 0 if compress else None,
                "provider": self.provider,
                "key": (
                    f"users/{owner_id.hex}/{file_id.hex}"
                    if owner_id is not None
                    else file_id.hex
                ),
            }
        )
        validate_writable_filename(stored.name)
        async with self.create_content(stored, upload_chunks(file)):
            yield stored

    @asynccontextmanager
    async def create_content(
        self, stored: FileVariant, chunks: AsyncIterator[bytes]
    ) -> AsyncGenerator[None]:
        """Publish a new object only if the caller commits its metadata."""
        writer = None
        key = stored.key
        try:
            writer = await self.storage.open(key, "wb", if_not_exists=True)
            await self.write_content(stored, writer, chunks)
        except (
            opendal.exceptions.AlreadyExists,
            opendal.exceptions.ConditionNotMatch,
        ) as exc:
            raise FileExistsError(key) from exc
        except BaseException:
            if writer is not None:
                await complete_on_cancel(self.storage.delete(key))
            raise
        try:
            yield
        except BaseException:
            if stored.key == key:
                await complete_on_cancel(self.storage.delete(key))
            raise

    async def write_content(
        self, stored: File, writer: opendal.file.AsyncFile, chunks: AsyncIterator[bytes]
    ) -> None:
        """Count the bytes written and close the writer before cleanup or publication."""
        size = stored.size
        compressed_size = stored.compressed_size
        digest = (
            hashlib.sha256()
            if stored.owner_id is not None and compressed_size is None
            else None
        )
        if compressed_size is not None:
            chunks = transcript_frames(chunks)
        try:
            async for chunk in chunks:
                size += len(chunk)
                if digest is not None:
                    digest.update(chunk)
                if compressed_size is not None:
                    chunk = await to_thread.run_sync(compress_frame, chunk)
                    compressed_size += len(chunk)
                if await writer.write(chunk) != len(chunk):
                    raise OSError("Incomplete file write")
        finally:
            await complete_on_cancel(writer.close())
        stored.size = size
        stored.compressed_size = compressed_size
        if digest is not None:
            stored.sha256 = digest.hexdigest()

    async def get(
        self, file_id: uuid.UUID, *, owner_id: uuid.UUID | None = None
    ) -> FileVariant:
        """Load metadata, or raise `FileNotFoundError` outside the owner's scope."""
        async with async_session() as session:
            stored = await session.one_or_none(
                File,
                expressions=[
                    File["id"] == file_id,
                    File["provider"] == self.provider,
                    File["owner_id"] == owner_id,
                ],
            )
        if stored is None:
            raise FileNotFoundError(str(file_id))
        return FileVariantAdapter.validate_python(stored)

    async def verified(
        self, file_id: uuid.UUID, *, owner_id: uuid.UUID | None
    ) -> FileVariant:
        """Retry the owner lookup once if an append raced the storage size check."""
        stored = await self.get(file_id, owner_id=owner_id)
        try:
            metadata = await self.storage.stat(stored.key)
        except opendal.exceptions.NotFound as exc:
            raise FileNotFoundError(stored.key) from exc
        if metadata.content_length > stored.storage_size:
            stored = await self.get(file_id, owner_id=owner_id)
        if metadata.content_length != stored.storage_size:
            raise ValueError("Stored content size differs from file metadata")
        return stored

    @asynccontextmanager
    async def copy(
        self,
        file_id: uuid.UUID,
        *,
        owner_id: uuid.UUID | None = None,
        media_type: str | None = None,
    ) -> AsyncGenerator[FileVariant]:
        """Copy a whole file directly through the storage provider.

        Preserve the filename and owner, with a fresh ID and storage key. A caller
        that has validated the content may supply its MIME type. The caller must
        commit the yielded metadata, as with `upload`; a failed block deletes the
        copy. A concurrent append that changes the copied size invalidates the copy.
        """
        source = await self.verified(file_id, owner_id=owner_id)
        copied_id = uuid7()
        copied = FileVariantAdapter.validate_python(
            {
                "id": copied_id,
                "owner_id": source.owner_id,
                "name": source.name,
                "size": source.size,
                "compressed_size": source.compressed_size,
                "provider": source.provider,
                "media_type": source.media_type if media_type is None else media_type,
                "key": (
                    f"users/{owner_id.hex}/{copied_id.hex}"
                    if owner_id is not None
                    else copied_id.hex
                ),
            }
        )
        async with self.copy_content(source, copied.key):
            yield copied

    @asynccontextmanager
    async def copy_content(self, source: File, key: str) -> AsyncGenerator[None]:
        """Keep a private copy only if the caller commits its new key."""
        if await self.storage.exists(key):
            raise FileExistsError(key)
        try:
            await self.storage.copy(source.key, key)
            metadata = await self.storage.stat(key)
            if metadata.content_length != source.storage_size:
                raise ValueError("Copied content size differs from the requested size")
            yield
        except BaseException:
            await self.storage.delete(key)
            raise

    @asynccontextmanager
    async def partial_copy(
        self,
        file_id: uuid.UUID,
        *,
        end: int,
        owner_id: uuid.UUID | None = None,
        media_type: str | None = None,
    ) -> AsyncGenerator[FileVariant]:
        """Read and write a prefix ending at an exclusive byte offset.

        Preserve the filename and owner with a fresh ID and storage key; callers
        may supply a validated MIME type. As with `copy`, the caller commits the
        yielded metadata and a failed block deletes the copy.
        """
        source = await self.verified(file_id, owner_id=owner_id)
        if not 0 <= end <= source.size:
            raise ValueError("Copy end must be within the stored file size")
        copied_id = uuid7()
        copied = FileVariantAdapter.validate_python(
            {
                "id": copied_id,
                "owner_id": source.owner_id,
                "name": source.name,
                "provider": source.provider,
                "size": 0,
                "media_type": source.media_type if media_type is None else media_type,
                "key": (
                    f"users/{owner_id.hex}/{copied_id.hex}"
                    if owner_id is not None
                    else copied_id.hex
                ),
            }
        )
        if source.compressed_size is not None:
            copied.compressed_size = 0
            async with (
                self.content(source, end=end) as chunks,
                self.create_content(copied, chunks),
            ):
                yield copied
            return
        try:
            data = await self.storage.read(source.key, size=end) if end else b""
        except opendal.exceptions.NotFound as exc:
            raise FileNotFoundError(source.key) from exc
        if len(data) != end:
            raise ValueError("Copied content size differs from the requested size")
        copied.size = end
        try:
            await self.storage.write(copied.key, data, if_not_exists=True)
        except (
            opendal.exceptions.AlreadyExists,
            opendal.exceptions.ConditionNotMatch,
        ) as exc:
            raise FileExistsError(copied.key) from exc
        try:
            yield copied
        except BaseException:
            await self.storage.delete(copied.key)
            raise

    async def shared(self, session: AsyncSession, file: File) -> bool:
        """Check for another reference while holding the database write transaction."""
        reference = select(File["id"]).where(
            File["provider"] == self.provider,
            File["key"] == file.key,
            File["id"] != file.id,
        )
        return await session.scalar(select(reference.exists())) is True

    async def append(
        self,
        file_id: uuid.UUID,
        file: BinaryIO,
        *,
        offset: int,
        owner_id: uuid.UUID | None = None,
        transcript: bool = False,
    ) -> FileVariant:
        """Append at the expected size, publishing metadata only after storage succeeds.

        The stream contains only new bytes; rewind it and leave it open at EOF.
        Keep the existing identity, filename, and MIME type. Storage changes cannot
        be undone if the commit fails.
        """
        if not self.storage.capability().write_can_append:
            raise ValueError("File storage does not support append")
        retention = (
            self.config.transcript_retention
            if transcript
            else self.config.unreferenced_retention
        )

        async def append_and_commit() -> FileVariant:
            async with async_session() as session, AsyncExitStack() as copies:
                stored = await session.one_or_none(
                    File,
                    expressions=[
                        File["id"] == file_id,
                        File["provider"] == self.provider,
                        File["owner_id"] == owner_id,
                    ],
                )
                if stored is None:
                    raise FileNotFoundError(str(file_id))
                if stored.size != offset:
                    raise FileOffsetConflict(stored.size)
                metadata = await self.storage.stat(stored.key)
                if metadata.content_length != stored.storage_size:
                    raise ValueError("Stored content size differs from file metadata")
                if stored.compressed_size is not None:
                    writer = await self.storage.open(stored.key, "wb", append=True)
                    await self.write_content(
                        stored, writer, upload_chunks(UploadFile(file))
                    )
                    if stored.size > offset:
                        stored.expires_at = datetime.now(UTC) + retention
                    await session.commit()
                    return FileVariantAdapter.validate_python(stored)
                await to_thread.run_sync(file.seek, 0)
                data = await to_thread.run_sync(file.read)
                if not data:
                    return FileVariantAdapter.validate_python(stored)
                if stored.sha256 is not None and owner_id is not None:
                    stored.sha256 = None
                    await session.flush()
                    if await self.shared(session, stored):
                        key = f"users/{owner_id.hex}/{uuid7().hex}"
                        await copies.enter_async_context(self.copy_content(stored, key))
                        stored.key = key
                await self.storage.write(stored.key, data, append=True)
                stored.size += len(data)
                stored.expires_at = datetime.now(UTC) + retention
                await session.commit()
                return FileVariantAdapter.validate_python(stored)

        async with self.lock(file_id):
            return await complete_on_cancel(append_and_commit())

    async def read(
        self, file_id: uuid.UUID, *, owner_id: uuid.UUID | None = None
    ) -> bytes:
        """Read the content addressed by persisted metadata."""
        stored = await self.verified(file_id, owner_id=owner_id)
        if stored.compressed_size is not None:
            with BytesIO() as data:
                async with self.content(stored) as chunks:
                    async for chunk in chunks:
                        data.write(chunk)
                return data.getvalue()
        try:
            data = await self.storage.read(stored.key, size=stored.size)
        except opendal.exceptions.NotFound as exc:
            raise FileNotFoundError(stored.key) from exc
        if len(data) != stored.size:
            raise ValueError("Stored content size differs from file metadata")
        return data

    @asynccontextmanager
    async def stored(
        self, file_id: uuid.UUID, *, owner_id: uuid.UUID
    ) -> AsyncGenerator[tuple[FileVariant, AsyncIterator[bytes]]]:
        """Stream the committed prefix even if another caller appends during delivery."""
        stored = await self.verified(file_id, owner_id=owner_id)
        async with self.content(stored) as chunks:
            yield stored, chunks

    @asynccontextmanager
    async def content(
        self, stored: File, *, end: int | None = None
    ) -> AsyncGenerator[AsyncIterator[bytes]]:
        """Stream a verified object up to an exclusive logical byte offset."""
        size = stored.storage_size
        if stored.compressed_size is None and end is not None:
            size = end
        # OpenDAL retries temporary reads from the failed offset, without replaying writes.
        storage = self.storage.layer(opendal.layers.RetryLayer(max_times=1))
        try:
            reader = await storage.open(stored.key, "rb", size=size)
        except opendal.exceptions.NotFound as exc:
            raise FileNotFoundError(stored.key) from exc
        try:
            async with (
                aclosing(prefetch(reader, expected_size=size)) as chunks,
                aclosing(decompress_frames(chunks, expected_size=stored.size, end=end))
                if stored.compressed_size is not None
                else nullcontext(chunks) as decoded,
            ):
                yield decoded
        except opendal.exceptions.NotFound as exc:
            raise FileNotFoundError(stored.key) from exc
        finally:
            await complete_on_cancel(reader.close())

    @asynccontextmanager
    async def dematerialize(
        self,
        source: StoredFileData | HabitatFileData,
        *,
        owner_id: uuid.UUID,
        invocation: Invocation | None = None,
    ) -> AsyncGenerator[OutboundAttachment]:
        """Open an authorized outbound reference without copying it to core."""
        if invocation is not None:
            invocation.interruption.check()
        if isinstance(source, HabitatFileData):
            if invocation is None or invocation.owner_id != owner_id:
                raise PermissionError("A habitat file requires its owner's invocation")
            async with self.live(source, invocation.workspace) as attachment:
                yield replace(
                    attachment,
                    chunks=interruptible(attachment.chunks, invocation.interruption),
                )
            return

        async with self.stored(source.file_id, owner_id=owner_id) as (stored, chunks):
            if invocation is not None:
                chunks = interruptible(chunks, invocation.interruption)
            yield OutboundAttachment(
                name=stored.name,
                media_type=stored.media_type,
                size=stored.size,
                chunks=chunks,
            )

    async def materialize(
        self, file_id: uuid.UUID, *, invocation: Invocation
    ) -> MaterializedFile:
        """Copy an owner-authorized file on demand and retain it for the thread.

        A fresh directory beneath <thread-id> in the attachments volume holds each
        copy. Successful copies survive invocation completion;
        only failed transfers are cleaned up. Thread archival is not implemented,
        so there is currently no automatic reclamation of successful copies.
        The project checkout and stored source are untouched. Managed habitats receive
        bytes through RPC, without staging on core. Native habitats use their own
        local filesystem. Callers needing provider uploads can read stored bytes
        without calling this operation.

        This is an owner-scoped internal operation. Callers must first authorize
        conversation visibility; a file ID is not a conversation access grant.
        """
        attachments = invocation.workspace.storage.attachments
        thread_directory = invocation.attachments
        if (
            attachments is None
            or thread_directory is None
            or invocation.owner_id is None
        ):
            raise ValueError(
                "File materialization requires an owned attachments volume"
            )
        invocation.interruption.check()
        filesystem = invocation.habitat.filesystem

        async def transfer(chunks: AsyncIterator[bytes], path: PurePosixPath) -> None:
            async with filesystem.open(str(path), "xb") as (writer, _):
                async for chunk in interruptible(chunks, invocation.interruption):
                    if await writer.write(chunk) != len(chunk):
                        raise OSError("Incomplete attachment write")

        allocated: PurePosixPath | None = None
        try:
            async with self.stored(file_id, owner_id=invocation.owner_id) as (
                stored,
                chunks,
            ):
                invocation.interruption.check()
                validate_writable_filename(stored.name)
                if not (await filesystem.stat(str(thread_directory.parent))).is_dir:
                    raise NotADirectoryError(str(thread_directory.parent))
                if await filesystem.realpath(str(thread_directory)) != str(
                    thread_directory
                ):
                    raise PermissionError(
                        "Attachment directory resolves outside its allocation"
                    )
                await invocation.habitat.mkdir(thread_directory, exist_ok=True)
                directory = thread_directory / str(uuid7())
                path = directory / stored.name
                materialized = MaterializedFile(
                    file=stored,
                    thread_id=invocation.thread_id,
                    volume_id=attachments.id,
                    relative_path=path.relative_to(thread_directory.parent),
                )
                await invocation.habitat.mkdir(directory)
                allocated = directory
                if await filesystem.realpath(str(directory)) != str(directory):
                    raise PermissionError(
                        "Attachment directory resolves outside its allocation"
                    )
                invocation.interruption.check()
                await transfer(chunks, path)
                return materialized
        except BaseException:
            if allocated is not None:
                with CancelScope(shield=True):
                    await filesystem.remove(str(allocated))
            raise

    async def resolve_reply_files[OutputT](
        self, event: ReactStreamEvent[OutputT], invocation: Invocation | None
    ) -> None:
        """Bind streamed segments and the final reply independently while the source is open."""
        if isinstance(event, ResultSegmentEvent) and isinstance(
            event.segment, FileSegment
        ):
            event.segment = await self.reply_file(event.segment, invocation)
        if not is_segment_result(event):
            return
        try:
            async with asyncio.TaskGroup() as tasks:
                pending = {
                    index: tasks.create_task(self.reply_file(segment, invocation))
                    for index, segment in enumerate(event.result.output)
                    if isinstance(segment, FileSegment)
                }
        except* RunInterrupted as errors:
            raise errors.exceptions[0] from None
        if pending:
            segments = list(event.result.output)
            for index, task in pending.items():
                segments[index] = task.result()
            event.result.output = segments

    async def reply_file(
        self, segment: FileSegment, invocation: Invocation | None
    ) -> FileSegment | TextSegment:
        """Only core may supply a reply file's thread and volume."""
        unavailable = TextSegment(data={"text": "[file unavailable]"})
        if invocation is None or invocation.owner_id is None:
            return unavailable
        try:
            match segment.data:
                case FileData(file=path):
                    source = await self.reference(path, invocation=invocation)
                    return FileSegment(data=source)
                case StoredFileData(file_id=file_id):
                    await self.verified(file_id, owner_id=invocation.owner_id)
                    return segment
                case HabitatFileData():
                    return unavailable
        except OSError, ValueError, HabitatError, NotImplementedError:
            return unavailable

    async def reference(self, path: str, *, invocation: Invocation) -> HabitatFileData:
        """Bind an agent path to its source volume and check access without reading."""
        source = invocation.workspace.reference(path)
        invocation.interruption.check()
        async with self.live(source, invocation.workspace):
            invocation.interruption.check()
            return source

    @asynccontextmanager
    async def open_attachment(
        self,
        source: FileData | StoredFileData | HabitatFileData,
        *,
        owner_id: uuid.UUID | None,
    ) -> AsyncGenerator[OutboundAttachment]:
        """Stream an authorized reply file, holding its volume through delivery."""
        if owner_id is None:
            raise PermissionError("File delivery requires a registered owner")
        if isinstance(source, StoredFileData):
            async with self.dematerialize(source, owner_id=owner_id) as attachment:
                yield attachment
            return
        if not isinstance(source, HabitatFileData):
            raise PermissionError("The file has no authorized source")
        async with self.live(source, owner_id) as attachment:
            yield attachment

    @asynccontextmanager
    async def live(
        self, source: HabitatFileData, access: Workspace | uuid.UUID
    ) -> AsyncGenerator[OutboundAttachment]:
        """Reuse the invocation workspace or mount the source volume for its owner."""
        if isinstance(access, Workspace):
            if (
                access.storage.owner_id is None
                or source.thread_id != access.storage.thread_id
            ):
                raise PermissionError("A file requires its owning thread's workspace")
            selected = access.mounts.get(source.volume_id)
            if selected is None:
                raise PermissionError("Volume is not selected by this workspace")
            connection = nullcontext((access.habitat, selected))
        else:
            if self.workspaces is None:
                raise HabitatError("Workspace access is unavailable")
            connection = self.workspaces.mount(
                source.thread_id, owner_id=access, volume_id=source.volume_id
            )
        async with connection as (habitat, mount):
            path = mount.resolve(source.relative_path)
            filesystem = habitat.filesystem
            resolved = PurePosixPath(await filesystem.realpath(str(path)))
            if not resolved.is_relative_to(mount.root):
                raise PermissionError("File resolves outside the authorized directory")
            async with (
                filesystem.open(str(resolved), "rb") as (reader, size),
                aclosing(prefetch(reader, expected_size=size)) as chunks,
            ):
                name = source.relative_path.name
                yield OutboundAttachment(
                    name=name,
                    media_type=mimetypes.guess_type(name)[0]
                    or "application/octet-stream",
                    size=size,
                    chunks=chunks,
                )

    async def schedule_expiry(self, session: AsyncSession, file_id: uuid.UUID) -> None:
        """Start retention in the transaction that releases a file reference."""
        stored = await session.get(File, file_id)
        if stored is None:
            raise FileNotFoundError(str(file_id))
        stored.expires_at = datetime.now(UTC) + self.config.unreferenced_retention

    async def cleanup_candidates(
        self, *, include_transcripts: bool = False
    ) -> AsyncGenerator[Sequence[File]]:
        """Stream expired files and their thumbnails, protecting current transcripts by default."""
        async with async_session() as session:
            async for uploads in session.partitions(
                File,
                expressions=[
                    File["provider"] == self.provider,
                    File["expires_at"] <= datetime.now(UTC),
                    File["owner_id"].is_not(None),
                    unreferenced_file(include_transcripts=include_transcripts),
                ],
                options=[joinedload(File["thumbnail"])],
                size=100,
                limit=None,
            ):
                yield uploads

    async def delete(
        self, file_id: uuid.UUID, *, owner_id: uuid.UUID | None = None
    ) -> None:
        """Apply foreign-key actions before deleting content and committing removal."""
        async with (
            self.lock(file_id),
            AsyncExitStack() as locks,
            async_session() as session,
        ):
            stored = await session.one_or_none(
                File,
                expressions=[
                    File["id"] == file_id,
                    File["provider"] == self.provider,
                    File["owner_id"] == owner_id,
                ],
                options=[joinedload(File["thumbnail"])],
            )
            if stored is None:
                raise FileNotFoundError(str(file_id))
            derivative = stored.thumbnail.value
            if derivative is not None:
                if (
                    derivative.owner_id != owner_id
                    or derivative.provider != self.provider
                ):
                    raise FileNotFoundError(str(derivative.id))
                await locks.enter_async_context(self.lock(derivative.id))
            await session.delete(stored)
            await session.flush()
            if derivative is not None:
                await session.delete(derivative)
                await session.flush()
                if not await self.shared(session, derivative):
                    await self.storage.delete(derivative.key)
            if not await self.shared(session, stored):
                await self.storage.delete(stored.key)
            await session.commit()
