"""File uploads over an authenticated transcript stream, independent of the harness."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from tempfile import SpooledTemporaryFile

from fastapi import UploadFile, WebSocket, WebSocketDisconnect
from octomate_protocol.stream import (
    StreamEof,
    StreamFinalize,
    StreamHello,
    StreamLine,
    StreamOpenSubagent,
    StreamSnapshotStart,
    StreamSnapshotStored,
    client_message_adapter,
)
from pydantic import UUID7
from starlette.datastructures import Headers

from octomate.schemas.files import FileVariant

SNAPSHOT_SPOOL_MAX_SIZE = 10 * 1024 * 1024


class FileTransferError(ValueError):
    """The peer violated the requested file transfer's framing or byte count."""


@dataclass
class SnapshotUpload:
    """One announced transcript and its buffered bytes."""

    request: StreamSnapshotStart
    file: UploadFile
    received: int = 0


@dataclass(eq=False)
class FileTransferSlot:
    """Upload state for one WebSocket; text frames remain the caller's to interpret.

    The caller supplies a persistence operation bound to the authenticated owner
    and destination. The peer supplies only the attached transcript's bytes.
    """

    websocket: WebSocket
    conversation_id: UUID7
    persist: Callable[[UploadFile, int], Awaitable[FileVariant]] | None
    filename: str
    content_type: str
    upload: SnapshotUpload | None = field(default=None, init=False)
    offset: int = 0
    stored_offset: int = 0  # End of the durably persisted transcript.

    async def finalize(self) -> None:
        """Ask the client to drain, upload its transcript, then send EOF."""
        await self.websocket.send_text(StreamFinalize().model_dump_json())

    async def receive(
        self,
    ) -> StreamHello | StreamOpenSubagent | StreamLine | StreamEof:
        """Consume upload frames, returning ordinary transcript messages to the caller."""
        while True:
            frame = await self.websocket.receive()
            if frame["type"] == "websocket.disconnect":
                raise WebSocketDisconnect(frame.get("code", 1000))
            data = frame.get("bytes")
            if isinstance(data, bytes):
                await self.receive_chunk(data)
                continue
            text = frame.get("text")
            if not isinstance(text, str):
                raise FileTransferError("Expected a text or binary WebSocket message")
            message = client_message_adapter.validate_json(text)
            upload = self.upload
            if isinstance(message, StreamEof):
                if self.persist is not None and (
                    self.offset != self.stored_offset or upload is not None
                ):
                    raise FileTransferError(
                        "Stream ended before the transcript was stored"
                    )
                return message
            if upload is not None:
                raise FileTransferError(
                    "Transcript messages cannot interrupt a snapshot upload"
                )
            if isinstance(message, StreamSnapshotStart):
                if (
                    self.persist is None
                    or message.conversation_id != self.conversation_id
                    or message.start != self.stored_offset
                    or message.end != self.offset
                    or message.end <= message.start
                ):
                    raise FileTransferError(
                        "Snapshot must match the drained transcript"
                    )
                self.upload = SnapshotUpload(
                    request=message,
                    file=UploadFile(
                        SpooledTemporaryFile(max_size=SNAPSHOT_SPOOL_MAX_SIZE),  # type: ignore[ty:invalid-argument-type]
                        filename=self.filename,
                        headers=Headers({"content-type": self.content_type}),
                    ),
                )
                continue
            if (
                isinstance(message, StreamLine)
                and message.conversation_id == self.conversation_id
            ):
                self.offset = message.end
            return message

    async def receive_chunk(self, data: bytes) -> None:
        """Persist exactly the announced bytes before acknowledging their storage."""
        upload = self.upload
        if self.persist is None or upload is None:
            raise FileTransferError(
                "No snapshot upload was announced on this connection"
            )
        size = upload.request.end - upload.request.start
        if not data or upload.received + len(data) > size:
            raise FileTransferError(
                "Snapshot bytes exceed the requested size or are empty"
            )
        await upload.file.write(data)
        upload.received += len(data)
        if upload.received != size:
            return
        await self.persist(upload.file, upload.request.start)
        self.stored_offset = upload.request.end
        await upload.file.close()
        self.upload = None
        await self.websocket.send_text(
            StreamSnapshotStored(
                transfer_id=upload.request.transfer_id
            ).model_dump_json()
        )

    async def close(self) -> None:
        """Release the upload buffer on disconnect."""
        upload = self.upload
        if upload is None:
            return
        self.upload = None
        await upload.file.close()
