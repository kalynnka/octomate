"""Tracked files with pluggable content storage."""

from __future__ import annotations

import mimetypes
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, BinaryIO

import opendal
from anyio import CancelScope, to_thread
from anyio import Path as AsyncPath
from fastapi import UploadFile
from pydantic_ai.workspaces import LocalWorkspaceBackend
from uuid_utils.compat import uuid7

from octomate.database import async_session
from octomate.habitat.base import ManagedHabitat
from octomate.habitat.reh.filesystem import RemoteFileSystem
from octomate.habitat.reh.workspace import WorkspaceFileSystem
from octomate.managers.base import Locks, Manager
from octomate.schemas.files import (
    File,
    FileVariant,
    FileVariantAdapter,
    MaterializedFile,
)
from octomate.types.files import FileProviderName
from octomate.utils import complete_on_cancel

if TYPE_CHECKING:
    from octomate.managers.habitat import Invocation


class FileOffsetConflict(ValueError):
    """An append starts at an offset that no longer matches the stored file."""

    size: int  # Retained byte count checked under the file lock.

    def __init__(self, size: int) -> None:
        super().__init__("Append offset does not match the stored file size")
        self.size = size


@dataclass
class FileManager(Manager, Locks[uuid.UUID]):
    """Keep file metadata in the database and contents in the injected OpenDAL operator.

    Every write gets a fresh ID and key; append extends an existing file. `get` returns
    metadata; `read` returns bytes. All lookups are scoped to the provider and owner.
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
            "fs", root=str(Path(".octomate/files").absolute())
        )
    )

    def __post_init__(self) -> None:
        if not self.storage.capability().write_with_if_not_exists:
            raise ValueError("File storage must support writes without overwriting")

    async def write(
        self, file: UploadFile, *, owner_id: uuid.UUID | None = None
    ) -> FileVariant:
        """Store complete content, then commit its validated metadata."""
        async with (
            self.upload(file, owner_id=owner_id) as stored,
            async_session() as session,
        ):
            session.add(stored)
            await session.commit()
        return stored

    @asynccontextmanager
    async def upload(
        self, file: UploadFile, *, owner_id: uuid.UUID | None = None
    ) -> AsyncGenerator[FileVariant]:
        """Upload content for metadata committed in the caller's transaction.

        The caller must add the yielded metadata and commit before leaving this
        context. If the block raises, delete the uploaded content.

        Filename comes from the upload; size is measured from its complete contents.
        An explicit MIME type takes precedence over filename-extension detection.
        Without either a MIME type or a known extension, use generic binary content.
        The filename must have no directories. Unrecognized MIME types use the
        base File metadata; content is not inspected to infer its format. The upload
        is rewound before reading and left open at EOF for its caller to close.
        """
        await file.seek(0)
        data = await file.read()
        media_type = (
            file.content_type
            or mimetypes.guess_type(file.filename or "")[0]
            or "application/octet-stream"
        ).split(";", 1)[0]
        file_id = uuid7()
        stored = FileVariantAdapter.validate_python(
            {
                "id": file_id,
                "owner_id": owner_id,
                "name": file.filename,
                "media_type": media_type.strip().lower(),
                "size": len(data),
                "provider": self.provider,
                "key": (
                    f"users/{owner_id.hex}/{file_id.hex}"
                    if owner_id is not None
                    else file_id.hex
                ),
            }
        )
        try:
            await self.storage.write(stored.key, data, if_not_exists=True)
        except (
            opendal.exceptions.AlreadyExists,
            opendal.exceptions.ConditionNotMatch,
        ) as exc:
            raise FileExistsError(stored.key) from exc
        try:
            yield stored
        except BaseException:
            await self.storage.delete(stored.key)
            raise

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
        copy. The source is locked while copying, then remains independently usable.
        """
        async with self.lock(file_id):
            source = await self.get(file_id, owner_id=owner_id)
            copied_id = uuid7()
            copied = FileVariantAdapter.validate_python(
                {
                    "id": copied_id,
                    "owner_id": source.owner_id,
                    "name": source.name,
                    "size": source.size,
                    "provider": source.provider,
                    "media_type": source.media_type
                    if media_type is None
                    else media_type,
                    "key": (
                        f"users/{owner_id.hex}/{copied_id.hex}"
                        if owner_id is not None
                        else copied_id.hex
                    ),
                }
            )
            try:
                metadata = await self.storage.stat(source.key)
            except opendal.exceptions.NotFound as exc:
                raise FileNotFoundError(source.key) from exc
            if metadata.content_length != source.size:
                raise ValueError("Stored content size differs from file metadata")
            if await self.storage.exists(copied.key):
                raise FileExistsError(copied.key)
            try:
                await self.storage.copy(source.key, copied.key)
                metadata = await self.storage.stat(copied.key)
                if metadata.content_length != source.size:
                    raise ValueError(
                        "Copied content size differs from the requested size"
                    )
            except BaseException:
                await self.storage.delete(copied.key)
                raise
        try:
            yield copied
        except BaseException:
            await self.storage.delete(copied.key)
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
        yielded metadata, a failed block deletes the copy, and the source lock is
        released before yielding.
        """
        async with self.lock(file_id):
            source = await self.get(file_id, owner_id=owner_id)
            if not 0 <= end <= source.size:
                raise ValueError("Copy end must be within the stored file size")
            try:
                metadata = await self.storage.stat(source.key)
                if metadata.content_length != source.size:
                    raise ValueError("Stored content size differs from file metadata")
                data = await self.storage.read(source.key, size=end) if end else b""
            except opendal.exceptions.NotFound as exc:
                raise FileNotFoundError(source.key) from exc
            if len(data) != end:
                raise ValueError("Copied content size differs from the requested size")
            copied_id = uuid7()
            copied = FileVariantAdapter.validate_python(
                {
                    "id": copied_id,
                    "owner_id": source.owner_id,
                    "name": source.name,
                    "provider": source.provider,
                    "size": end,
                    "media_type": source.media_type
                    if media_type is None
                    else media_type,
                    "key": (
                        f"users/{owner_id.hex}/{copied_id.hex}"
                        if owner_id is not None
                        else copied_id.hex
                    ),
                }
            )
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

    async def append(
        self,
        file_id: uuid.UUID,
        file: BinaryIO,
        *,
        offset: int,
        owner_id: uuid.UUID | None = None,
    ) -> FileVariant:
        """Append at the expected size, publishing metadata only after storage succeeds.

        The stream contains only new bytes; rewind it and leave it open at EOF.
        Keep the existing identity, filename, and MIME type. Storage changes cannot
        be undone if the commit fails.
        """
        if not self.storage.capability().write_can_append:
            raise ValueError("File storage does not support append")

        async def append_and_commit() -> FileVariant:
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
                if stored.size != offset:
                    raise FileOffsetConflict(stored.size)
                metadata = await self.storage.stat(stored.key)
                if metadata.content_length != stored.size:
                    raise ValueError("Stored content size differs from file metadata")
                await to_thread.run_sync(file.seek, 0)
                data = await to_thread.run_sync(file.read)
                if data:
                    await self.storage.write(stored.key, data, append=True)
                    stored.size += len(data)
                    await session.commit()
                return FileVariantAdapter.validate_python(stored)

        async with self.lock(file_id):
            return await complete_on_cancel(append_and_commit())

    async def read(
        self, file_id: uuid.UUID, *, owner_id: uuid.UUID | None = None
    ) -> bytes:
        """Read the content addressed by persisted metadata."""
        async with self.lock(file_id):
            stored = await self.get(file_id, owner_id=owner_id)
            try:
                data = await self.storage.read(stored.key)
            except opendal.exceptions.NotFound as exc:
                raise FileNotFoundError(stored.key) from exc
            if len(data) != stored.size:
                raise ValueError("Stored content size differs from file metadata")
            return data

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
        Copies use whole-buffer filesystem I/O, as does the existing RPC client.
        """
        attachments = invocation.workspace.attachments
        if (
            attachments is None
            or invocation.attachments is None
            or invocation.owner_id is None
        ):
            raise ValueError(
                "File materialization requires an owned attachments volume"
            )
        invocation.interruption.check()
        stored = await self.get(file_id, owner_id=invocation.owner_id)
        data = await self.read(file_id, owner_id=invocation.owner_id)
        if len(data) != stored.size:
            raise ValueError("Stored file changed while preparing materialization")
        root = str(invocation.habitat.path(attachments))
        filesystem = (
            WorkspaceFileSystem(invocation.habitat, root)
            if isinstance(invocation.habitat, ManagedHabitat)
            else LocalWorkspaceBackend(root)
        )
        root = await filesystem.realpath(root)
        thread_directory = invocation.attachments
        if await filesystem.realpath(str(thread_directory)) != str(thread_directory):
            raise PermissionError(
                "Attachment directory resolves outside its allocation"
            )
        await filesystem.make_dir(str(thread_directory))
        relative = PurePosixPath(str(invocation.thread_id)) / str(uuid7()) / stored.name
        directory = str(PurePosixPath(root) / relative.parent)
        if isinstance(invocation.habitat, ManagedHabitat):
            await RemoteFileSystem(await invocation.habitat.rpc()).mkdir(directory)
        else:
            await AsyncPath(directory).mkdir()
        materialized = MaterializedFile(
            file=stored,
            thread_id=invocation.thread_id,
            volume_id=attachments.id,
            relative_path=relative,
        )
        try:
            if await filesystem.realpath(directory) != directory:
                raise PermissionError(
                    "Attachment directory resolves outside its allocation"
                )
            invocation.interruption.check()
            await filesystem.write_bytes(
                str(PurePosixPath(directory) / stored.name), data
            )
            return materialized
        except BaseException:
            with CancelScope(shield=True):
                await filesystem.remove(directory)
            raise

    async def delete(
        self, file_id: uuid.UUID, *, owner_id: uuid.UUID | None = None
    ) -> None:
        """Apply foreign-key actions before deleting content and committing removal."""
        async with self.lock(file_id), async_session() as session:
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
            await session.delete(stored)
            await session.flush()
            await self.storage.delete(stored.key)
            await session.commit()
