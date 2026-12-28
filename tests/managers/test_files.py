"""Tracked file lifecycle over OpenDAL filesystem storage."""

import asyncio
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from tempfile import SpooledTemporaryFile, TemporaryFile
from unittest.mock import AsyncMock, Mock

import opendal
import pytest
from anyio import Path as AsyncPath
from arcanus.materia.sqlalchemy import AsyncSession, selectinload
from fastapi import UploadFile
from octomate_protocol.visualizations import HtmlReference, HtmlSnapshot
from PIL import Image as PillowImage
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.datastructures import Headers
from uuid_utils.compat import uuid7

from octomate.config import FileConfig
from octomate.database import async_session
from octomate.managers.files import (
    CHUNK_SIZE,
    FileLimitExceeded,
    FileManager,
    FileOffsetConflict,
)
from octomate.schemas.files import (
    Binary,
    File,
    Gif,
    Html,
    Image,
    InlineAttachment,
    InvalidFilename,
    Jpeg,
    Json,
    Jsonl,
    Markdown,
    Png,
    Text,
    Webp,
)
from tests.support.users import a_user


@pytest.fixture
def storage(tmp_path: Path) -> opendal.AsyncOperator:
    return opendal.AsyncOperator("fs", root=str(tmp_path / "contents"))


async def test_native_attachment_limit_precedes_storage_without_a_tailer(
    in_memory_engine: AsyncEngine, storage: opendal.AsyncOperator
) -> None:
    files = FileManager(storage=storage, config=FileConfig(max_files_per_message=1))
    owner = await a_user()
    items = [
        InlineAttachment(name=name, media_type="text/plain", data=b"notes")
        for name in ("one.txt", "two.txt")
    ]
    with pytest.raises(FileLimitExceeded, match="Too many attachments"):
        await files.store_native_attachments(items, owner_id=owner.id)
    snapshots = [
        HtmlSnapshot(reference=HtmlReference(path=Path(path)), html="<p>Test</p>")
        for path in ("/workspace/a.html", "/workspace/b.html")
    ]
    with pytest.raises(FileLimitExceeded, match="Too many attachments"):
        await anext(files.store_native_html(snapshots, owner_id=owner.id))
    async with async_session() as session:
        assert await session.count(File) == 0


async def test_native_attachment_skips_rendering_when_previews_are_disabled(
    in_memory_engine: AsyncEngine,
    storage: opendal.AsyncOperator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = FileManager(storage=storage, config=FileConfig(generate_thumbnails=False))
    owner = await a_user()
    render = AsyncMock()
    monkeypatch.setattr("octomate.managers.files.thumbnail", render)
    source = InlineAttachment(
        name="slide.pdf", media_type="application/pdf", data=b"original"
    )
    [stored] = await files.store_native_attachments([source], owner_id=owner.id)
    render.assert_not_awaited()
    assert stored.thumbnail_id is None
    assert await files.read(stored.id, owner_id=owner.id) == source.data


@pytest.mark.parametrize("data", [b"", bytes(range(256)), "你好".encode()])
async def test_round_trip_and_metadata(
    in_memory_engine: AsyncEngine, storage: opendal.AsyncOperator, data: bytes
) -> None:
    files = FileManager(storage=storage)
    stored = await files.write(
        UploadFile(
            BytesIO(data),
            filename="transcript.jsonl",
            headers=Headers({"content-type": "application/jsonl"}),
        )
    )

    reloaded = await FileManager(storage=storage).get(stored.id)
    assert reloaded.model_dump() == stored.model_dump()
    assert reloaded.size == len(data)
    assert reloaded.media_type == "application/jsonl"
    assert reloaded.name == "transcript.jsonl"
    assert reloaded.provider == "filesystem"
    assert reloaded.created_at.utcoffset() is not None
    assert await FileManager(storage=storage).read(stored.id) == data


async def test_stream_keeps_its_original_size_during_append(
    in_memory_engine: AsyncEngine, storage: opendal.AsyncOperator
) -> None:
    files = FileManager(storage=storage)
    owner = await a_user()
    original = b"a" * (CHUNK_SIZE + 1)
    stored = await files.write(
        UploadFile(BytesIO(original), filename="note"), owner_id=owner.id
    )
    async with files.stored(stored.id, owner_id=owner.id) as (snapshot, chunks):
        async with asyncio.timeout(3):
            await files.append(
                stored.id, BytesIO(b"new"), offset=stored.size, owner_id=owner.id
            )
        assert snapshot.size == len(original)
        assert b"".join([chunk async for chunk in chunks]) == original
    assert await files.read(stored.id, owner_id=owner.id) == original + b"new"


async def test_read_refreshes_metadata_after_a_concurrent_append(
    in_memory_engine: AsyncEngine, storage: opendal.AsyncOperator
) -> None:
    files = FileManager(storage=storage)
    stored = await files.write(UploadFile(BytesIO(b"first"), filename="note"))

    async def append_before_stat(key: str) -> opendal.types.Metadata:
        await files.append(stored.id, BytesIO(b"second"), offset=stored.size)
        return await storage.stat(key)

    backend = Mock(wraps=storage)
    backend.stat = AsyncMock(side_effect=append_before_stat)
    reader = FileManager(storage=backend)
    assert await reader.read(stored.id) == b"firstsecond"


@pytest.mark.parametrize("delta", [b"", b"second\n"])
@pytest.mark.parametrize("on_disk", [False, True])
async def test_append_preserves_identity_and_updates_persisted_size(
    in_memory_engine: AsyncEngine,
    storage: opendal.AsyncOperator,
    delta: bytes,
    on_disk: bool,
) -> None:
    files = FileManager(storage=storage)
    original = await files.write(UploadFile(BytesIO(b"first\n"), filename="note"))
    mocked_storage = Mock(wraps=storage)
    mocked_storage.write = AsyncMock(wraps=storage.write)
    files.storage = mocked_storage

    with TemporaryFile() if on_disk else BytesIO() as stream:
        stream.write(delta)
        updated = await files.append(original.id, stream, offset=original.size)
        assert not stream.closed
        assert stream.read() == b""

    assert updated.id == original.id
    assert updated.key == original.key
    assert updated.name == original.name
    assert updated.media_type == original.media_type
    assert updated.size == original.size + len(delta)
    assert original.size == len(b"first\n")
    assert (await files.get(original.id)).size == updated.size
    assert await files.read(original.id) == b"first\n" + delta
    if delta:
        mocked_storage.write.assert_awaited_once_with(original.key, delta, append=True)
    else:
        mocked_storage.write.assert_not_awaited()


@pytest.mark.parametrize("compress", [False, True])
async def test_append_refreshes_file_expiry_only_for_new_bytes(
    in_memory_engine: AsyncEngine, storage: opendal.AsyncOperator, compress: bool
) -> None:
    retention = timedelta(days=7)
    files = FileManager(
        storage=storage, config=FileConfig(unreferenced_retention=retention)
    )
    owner = await a_user()
    expired = datetime.now(UTC) - timedelta(days=1)
    async with (
        files.upload(
            UploadFile(BytesIO(b"first\n"), filename="note"),
            owner_id=owner.id,
            compress=compress,
        ) as original,
        async_session() as session,
    ):
        original.expires_at = expired
        await files.persist(session, original)
        await session.commit()

    await files.append(original.id, BytesIO(), offset=original.size, owner_id=owner.id)
    assert (await files.get(original.id, owner_id=owner.id)).expires_at == expired
    before = datetime.now(UTC)
    await files.append(
        original.id, BytesIO(b"second\n"), offset=original.size, owner_id=owner.id
    )
    stored = await files.get(original.id, owner_id=owner.id)
    assert stored.expires_at is not None
    assert before + retention <= stored.expires_at <= datetime.now(UTC) + retention


async def test_cancelled_append_commits_the_bytes_already_written(
    in_memory_engine: AsyncEngine,
    storage: opendal.AsyncOperator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = FileManager(storage=storage)
    original = await files.write(UploadFile(BytesIO(b"first\n"), filename="note"))
    committing = asyncio.Event()
    resume = asyncio.Event()
    commit = AsyncSession.commit

    def owned_session() -> AsyncSession:
        session = async_session()
        session.info["owner"] = asyncio.current_task()
        return session

    async def pause_commit(session: AsyncSession) -> None:
        committing.set()
        await resume.wait()
        assert asyncio.current_task() is session.info["owner"]
        await commit(session)

    monkeypatch.setattr("octomate.managers.files.async_session", owned_session)
    monkeypatch.setattr(AsyncSession, "commit", pause_commit)
    async with asyncio.timeout(5):
        append = asyncio.create_task(
            files.append(original.id, BytesIO(b"second\n"), offset=original.size)
        )
        await committing.wait()
        append.cancel()
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await append

    assert await files.read(original.id) == b"first\nsecond\n"
    with pytest.raises(FileOffsetConflict) as conflict:
        await files.append(original.id, BytesIO(b"second\n"), offset=original.size)
    assert conflict.value.size == len(b"first\nsecond\n")


async def test_append_refuses_a_stale_offset(
    in_memory_engine: AsyncEngine, storage: opendal.AsyncOperator
) -> None:
    files = FileManager(storage=storage)
    original = await files.write(UploadFile(BytesIO(b"first\n"), filename="note"))
    await files.append(original.id, BytesIO(b"second\n"), offset=original.size)

    with pytest.raises(FileOffsetConflict, match="Append offset") as conflict:
        await files.append(original.id, BytesIO(b"again\n"), offset=original.size)

    assert conflict.value.size == len(b"first\nsecond\n")
    assert await files.read(original.id) == b"first\nsecond\n"


async def test_append_is_scoped_to_the_owner(
    in_memory_engine: AsyncEngine, storage: opendal.AsyncOperator
) -> None:
    files = FileManager(storage=storage)
    owner = await a_user()
    other = await a_user("other")
    original = await files.write(
        UploadFile(BytesIO(b"private\n"), filename="note"), owner_id=owner.id
    )

    with pytest.raises(FileNotFoundError):
        await files.append(
            original.id,
            BytesIO(b"foreign\n"),
            offset=original.size,
            owner_id=other.id,
        )

    assert await files.read(original.id, owner_id=owner.id) == b"private\n"


@pytest.mark.parametrize("failure", ["storage", "commit"])
async def test_failed_append_leaves_metadata_unchanged(
    in_memory_engine: AsyncEngine,
    storage: opendal.AsyncOperator,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    files = FileManager(storage=storage)
    original = await files.write(UploadFile(BytesIO(b"first\n"), filename="note"))
    with monkeypatch.context() as patch:
        if failure == "storage":
            mocked_storage = Mock(wraps=storage)
            mocked_storage.write = AsyncMock(side_effect=RuntimeError("append failed"))
            patch.setattr(files, "storage", mocked_storage)
        else:
            patch.setattr(
                AsyncSession,
                "commit",
                AsyncMock(side_effect=RuntimeError("commit failed")),
            )
        with pytest.raises(RuntimeError, match="failed"):
            await files.append(original.id, BytesIO(b"second\n"), offset=original.size)

    assert (await files.get(original.id)).size == original.size
    if failure == "storage":
        assert await files.read(original.id) == b"first\n"
    else:
        assert await storage.read(original.key) == b"first\nsecond\n"
        with pytest.raises(ValueError, match="differs from file metadata"):
            await files.read(original.id)
        with pytest.raises(ValueError, match="differs from file metadata"):
            await files.append(original.id, BytesIO(b"retry\n"), offset=original.size)


async def test_append_refuses_unsupported_storage(
    in_memory_engine: AsyncEngine, storage: opendal.AsyncOperator
) -> None:
    files = FileManager(storage=storage)
    original = await files.write(UploadFile(BytesIO(b"first\n"), filename="note"))
    mocked_storage = Mock(wraps=storage)
    mocked_storage.capability = Mock(return_value=Mock(write_can_append=False))
    mocked_storage.write = AsyncMock()
    files.storage = mocked_storage

    with pytest.raises(ValueError, match="does not support append"):
        await files.append(original.id, BytesIO(b"second\n"), offset=original.size)

    mocked_storage.write.assert_not_awaited()


async def test_repeated_filenames_have_independent_storage(
    in_memory_engine: AsyncEngine, storage: opendal.AsyncOperator
) -> None:
    files = FileManager(storage=storage)
    first = await files.write(UploadFile(BytesIO(b"first"), filename="note.txt"))
    second = await files.write(UploadFile(BytesIO(b"second"), filename="note.txt"))

    assert first.id != second.id
    assert first.key != second.key
    assert first.media_type == "text/plain"
    assert await files.read(first.id) == b"first"
    assert await files.read(second.id) == b"second"


@pytest.mark.parametrize("max_size", [1, 1024])
async def test_upload_metadata_and_complete_content(
    in_memory_engine: AsyncEngine, storage: opendal.AsyncOperator, max_size: int
) -> None:
    upload = UploadFile(
        SpooledTemporaryFile(max_size=max_size),  # type: ignore[ty:invalid-argument-type]
        filename="notes.md",
        headers=Headers({"content-type": "Text/Markdown; charset=utf-8"}),
        size=999,
    )
    try:
        await upload.write(b"# Complete contents")
        await upload.seek(5)
        files = FileManager(storage=storage)
        stored = await files.write(upload)

        assert isinstance(stored, Markdown)
        assert stored.name == "notes.md"
        assert stored.size == len(b"# Complete contents")
        assert await files.read(stored.id) == b"# Complete contents"
        assert not upload.file.closed
        assert await upload.read() == b""
    finally:
        await upload.close()


async def test_storage_counts_actual_bytes_independently_of_attachment_limits(
    in_memory_engine: AsyncEngine, storage: opendal.AsyncOperator
) -> None:
    files = FileManager(
        storage=storage,
        config=FileConfig.model_validate({"max_file_size": 1}),
    )
    data = b"x" * (CHUNK_SIZE + 1)
    upload = UploadFile(BytesIO(data), size=1, filename="transcript.jsonl")
    upload.read = AsyncMock(wraps=upload.read)
    stored = await files.write(upload)
    assert stored.size == len(data)
    assert await storage.read(stored.key) == data
    assert [call.args[0] for call in upload.read.await_args_list] == [CHUNK_SIZE] * 3


async def test_cancelled_upload_removes_partial_content(
    in_memory_engine: AsyncEngine, storage: opendal.AsyncOperator
) -> None:
    files = FileManager(storage=storage)
    paused = asyncio.Event()
    upload = UploadFile(BytesIO(b"x" * CHUNK_SIZE), filename="movie.mp4")

    async def read(size: int) -> bytes:
        if upload.file.tell():
            paused.set()
            await asyncio.Event().wait()
        return upload.file.read(size)

    upload.read = AsyncMock(side_effect=read)
    task = asyncio.create_task(files.write(upload))
    await asyncio.wait_for(paused.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [entry.path async for entry in await storage.list("/")] == ["/"]
    async with async_session() as session:
        assert not await session.list(File)


async def test_missing_upload_filename_is_rejected_before_storage(
    in_memory_engine: AsyncEngine,
    storage: opendal.AsyncOperator,
) -> None:
    mocked_storage = Mock(wraps=storage)
    mocked_storage.open = AsyncMock()
    with pytest.raises(ValidationError, match="name"):
        await FileManager(storage=mocked_storage).write(
            UploadFile(BytesIO(b"contents"))
        )
    mocked_storage.open.assert_not_awaited()


async def test_delete_removes_content_and_metadata(
    in_memory_engine: AsyncEngine, storage: opendal.AsyncOperator
) -> None:
    files = FileManager(storage=storage)
    stored = await files.write(UploadFile(BytesIO(b"contents"), filename="note"))
    await files.delete(stored.id)

    with pytest.raises(FileNotFoundError):
        await files.get(stored.id)
    with pytest.raises(opendal.exceptions.NotFound):
        await storage.read(stored.key)


async def test_missing_file(
    in_memory_engine: AsyncEngine, storage: opendal.AsyncOperator
) -> None:
    files = FileManager(storage=storage)
    file_id = uuid7()
    with pytest.raises(FileNotFoundError):
        await files.get(file_id)
    with pytest.raises(FileNotFoundError):
        await files.read(file_id)
    with pytest.raises(FileNotFoundError):
        await files.delete(file_id)


async def test_other_provider_cannot_read_or_delete(
    in_memory_engine: AsyncEngine, storage: opendal.AsyncOperator
) -> None:
    files = FileManager(storage=storage)
    stored = await files.write(UploadFile(BytesIO(b"contents"), filename="note"))
    async with async_session() as session:
        row = await session.one(File, expressions=[File["id"] == stored.id])
        row.provider = "s3"
        await session.commit()

    with pytest.raises(FileNotFoundError):
        await files.read(stored.id)
    with pytest.raises(FileNotFoundError):
        await files.delete(stored.id)
    assert await storage.read(stored.key) == b"contents"


async def test_unknown_provider_is_rejected_before_storage(
    in_memory_engine: AsyncEngine,
    storage: opendal.AsyncOperator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mocked_storage = Mock(wraps=storage)
    mocked_storage.open = AsyncMock()
    files = FileManager(storage=mocked_storage)
    monkeypatch.setattr(files, "provider", "unknown")
    with pytest.raises(ValidationError, match="literal_error"):
        await files.write(UploadFile(BytesIO(b"contents"), filename="note"))
    mocked_storage.open.assert_not_awaited()


@pytest.mark.parametrize(
    "name",
    [
        "",
        ".",
        "..",
        "../note.txt",
        "folder/note.txt",
        "/note.txt",
        "note.txt/",
        "C:\\note.txt",
        "folder\\note.txt",
        "C:note.txt",
        "note\x00.txt",
        "note\n.txt",
        "note\t.txt",
        "note\x7f.txt",
        "note\x85.txt",
        "a" * 256,
        "图" * 84 + ".png",
    ],
)
async def test_filename_validation_precedes_storage(
    in_memory_engine: AsyncEngine,
    storage: opendal.AsyncOperator,
    name: str,
) -> None:
    mocked_storage = Mock(wraps=storage)
    mocked_storage.open = AsyncMock()
    with pytest.raises((ValidationError, InvalidFilename), match="filename"):
        await FileManager(storage=mocked_storage).write(
            UploadFile(BytesIO(b"contents"), filename=name)
        )
    mocked_storage.open.assert_not_awaited()


async def test_thumbnail_suffix_fits_a_maximum_length_unicode_filename(
    in_memory_engine: AsyncEngine,
    storage: opendal.AsyncOperator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = FileManager(storage=storage)
    monkeypatch.setattr(
        "octomate.managers.files.thumbnail", AsyncMock(return_value=b"preview")
    )
    stem = "ab" + "图" * 83
    source = BytesIO()
    PillowImage.new("RGB", (20, 10)).save(source, "PNG")
    stored = await files.store_attachment(
        UploadFile(source, filename=f"{stem}.png"), owner_id=None
    )
    assert stored.name == f"{stem}.png"
    assert stored.thumbnail_id is not None
    preview = await files.get(stored.thumbnail_id)
    assert preview.name == f"{stem[:-1]}.webp"


@pytest.mark.parametrize(
    ("name", "media_type", "expected"),
    [
        ("data.bin", "application/octet-stream", Binary),
        ("notes.txt", "text/plain", Text),
        ("README.md", "text/markdown", Markdown),
        ("chart.html", "text/html; charset=utf-8", Html),
        ("config.json", "application/json", Json),
        ("session.jsonl", "application/jsonl", Jsonl),
        ("animation.gif", "image/gif", Gif),
        ("screenshot.png", "image/png", Png),
        ("photo.jpg", "image/jpeg", Jpeg),
        ("photo.jpeg", "image/jpeg", Jpeg),
        ("thumbnail.webp", "image/webp", Webp),
    ],
)
async def test_mime_type_restores_concrete_subtype(
    in_memory_engine: AsyncEngine,
    storage: opendal.AsyncOperator,
    name: str,
    media_type: str,
    expected: type[File],
) -> None:
    files = FileManager(storage=storage)
    stored = await files.write(
        UploadFile(
            BytesIO(b"contents"),
            filename=name,
            headers=Headers({"content-type": media_type}),
        )
    )
    assert type(stored) is expected
    assert type(await FileManager(storage=storage).get(stored.id)) is expected
    async with async_session() as session:
        rows = await session.list(File)
    assert len(rows) == 1
    assert type(rows[0]) is expected
    for instance in (stored, rows[0]):
        with pytest.raises(ValidationError, match="frozen"):
            instance.__setattr__("media_type", "application/x-changed")


async def test_file_thumbnail_round_trip_and_removal(
    in_memory_engine: AsyncEngine, storage: opendal.AsyncOperator
) -> None:
    files = FileManager(storage=storage)
    thumbnail = await files.write(
        UploadFile(
            BytesIO(b"preview"),
            filename="thumbnail.webp",
            headers=Headers({"content-type": "image/webp"}),
        )
    )
    async with (
        files.upload(
            UploadFile(BytesIO(b"original"), filename="report.pdf")
        ) as original,
        async_session() as session,
    ):
        original.thumbnail_id = thumbnail.id
        session.add(original)
        await session.commit()

    async with async_session() as session:
        stored = await session.get(
            File, original.id, options=[selectinload(File["thumbnail"])]
        )
        assert stored is not None
        assert stored.thumbnail_id == thumbnail.id
        assert isinstance(stored.thumbnail.value, Webp)
        assert stored.thumbnail.value.id == thumbnail.id

    await files.delete(thumbnail.id)
    assert (await files.get(original.id)).thumbnail_id is None
    assert await files.read(original.id) == b"original"


async def test_write_links_prepared_thumbnail_and_delete_removes_both_files(
    in_memory_engine: AsyncEngine, storage: opendal.AsyncOperator
) -> None:
    owner = await a_user()
    other = await a_user("other")
    files = FileManager(storage=storage, provider="s3")
    stored = await files.write(
        UploadFile(BytesIO(b"original"), filename="photo.png"),
        owner_id=owner.id,
        thumbnail=UploadFile(BytesIO(b"prepared"), filename="small.webp"),
    )
    assert stored.thumbnail_id is not None

    reloaded = await files.get(stored.id, owner_id=owner.id)
    assert reloaded.thumbnail_id == stored.thumbnail_id
    preview = await files.get(stored.thumbnail_id, owner_id=owner.id)
    assert isinstance(preview, Webp)
    assert preview.name == "small.webp"
    assert preview.thumbnail_id is None
    assert preview.owner_id == owner.id
    assert preview.provider == "s3"
    assert preview.key == f"users/{owner.id.hex}/{preview.id.hex}"
    assert await files.read(preview.id, owner_id=owner.id) == b"prepared"
    with pytest.raises(FileNotFoundError):
        await files.read(preview.id, owner_id=other.id)
    with pytest.raises(FileNotFoundError):
        await files.delete(stored.id, owner_id=other.id)
    assert await files.read(stored.id, owner_id=owner.id) == b"original"

    await files.delete(stored.id, owner_id=owner.id)
    for item in (stored, preview):
        with pytest.raises(FileNotFoundError):
            await files.get(item.id, owner_id=owner.id)
        assert not await storage.exists(item.key)


async def test_attachment_delete_refuses_another_owners_thumbnail(
    in_memory_engine: AsyncEngine, storage: opendal.AsyncOperator
) -> None:
    owner = await a_user()
    other = await a_user("other")
    files = FileManager(storage=storage)
    preview = await files.write(
        UploadFile(BytesIO(b"private"), filename="preview.webp"), owner_id=other.id
    )
    async with (
        files.upload(
            UploadFile(BytesIO(b"original"), filename="report.pdf"), owner_id=owner.id
        ) as original,
        async_session() as session,
    ):
        original.thumbnail_id = preview.id
        session.add(original)
        await session.commit()
    with pytest.raises(FileNotFoundError):
        await files.delete(original.id, owner_id=owner.id)
    assert await files.read(preview.id, owner_id=other.id) == b"private"
    assert await files.read(original.id, owner_id=owner.id) == b"original"


async def test_write_rejects_incompatible_thumbnail_metadata(
    in_memory_engine: AsyncEngine, storage: opendal.AsyncOperator
) -> None:
    files = FileManager(storage=storage)
    with pytest.raises(ValueError, match="WebP"):
        await files.write(
            UploadFile(BytesIO(b"original"), filename="report.pdf"),
            thumbnail=UploadFile(BytesIO(b"preview"), filename="preview.png"),
        )
    async with async_session() as session:
        assert not await session.list(File)


async def test_image_parent_query_selects_only_image_subtypes(
    in_memory_engine: AsyncEngine, storage: opendal.AsyncOperator
) -> None:
    files = FileManager(storage=storage)
    await files.write(
        UploadFile(
            BytesIO(b"# Title"),
            filename="README.md",
            headers=Headers({"content-type": "text/markdown"}),
        )
    )
    gif = await files.write(
        UploadFile(
            BytesIO(b"gif"),
            filename="animation.gif",
            headers=Headers({"content-type": "image/gif"}),
        )
    )
    png = await files.write(
        UploadFile(
            BytesIO(b"png"),
            filename="screenshot.png",
            headers=Headers({"content-type": "image/png"}),
        )
    )
    jpeg = await files.write(
        UploadFile(
            BytesIO(b"jpeg"),
            filename="photo.jpg",
            headers=Headers({"content-type": "image/jpeg"}),
        )
    )

    async with async_session() as session:
        images = await session.list(Image)
    assert {image.id for image in images} == {gif.id, png.id, jpeg.id}
    assert {type(image) for image in images} == {Gif, Png, Jpeg}


@pytest.mark.parametrize(
    ("filename", "content_type", "media_type", "file_type"),
    [
        ("report.html", None, "text/html", Html),
        ("image.PNG", None, "image/png", Png),
        ("notes.txt", None, "text/plain", Text),
        ("data.unknown-extension", None, "application/octet-stream", Binary),
        ("README", None, "application/octet-stream", Binary),
        ("report.html", "text/plain", "text/plain", Text),
        ("image.png", "application/octet-stream", "application/octet-stream", Binary),
    ],
)
async def test_upload_infers_extension_when_content_type_is_absent(
    in_memory_engine: AsyncEngine,
    storage: opendal.AsyncOperator,
    filename: str,
    content_type: str | None,
    media_type: str,
    file_type: type[File],
) -> None:
    files = FileManager(storage=storage)
    stored = await files.write(
        UploadFile(
            BytesIO(b"content"),
            filename=filename,
            headers=Headers({"content-type": content_type}) if content_type else None,
        )
    )
    assert isinstance(stored, file_type)
    assert stored.media_type == media_type
    assert isinstance(await files.get(stored.id), file_type)


@pytest.mark.parametrize("media_type", ["application/pdf", "application/x-custom"])
async def test_unrecognized_mime_type_round_trips_as_base_file(
    in_memory_engine: AsyncEngine,
    storage: opendal.AsyncOperator,
    media_type: str,
) -> None:
    files = FileManager(storage=storage)
    stored = await files.write(
        UploadFile(
            BytesIO(b"contents"),
            filename="data.custom",
            headers=Headers({"content-type": media_type}),
        )
    )
    assert type(stored) is File
    assert stored.media_type == media_type
    restored = await FileManager(storage=storage).get(stored.id)
    assert type(restored) is File
    with pytest.raises(ValidationError, match="frozen"):
        restored.__setattr__("media_type", "text/plain")
    assert restored.model_dump() == stored.model_dump()
    assert await files.read(stored.id) == b"contents"
    async with async_session() as session:
        rows = await session.list(File)
        assert len(rows) == 1
        assert type(rows[0]) is File
        assert rows[0].media_type == media_type
        assert not await session.list(Image)
    await files.delete(stored.id)
    with pytest.raises(FileNotFoundError):
        await files.get(stored.id)


async def test_filename_is_preserved(
    in_memory_engine: AsyncEngine, storage: opendal.AsyncOperator
) -> None:
    stored = await FileManager(storage=storage).write(
        UploadFile(
            BytesIO(b"# Notes"),
            filename="项目 notes.md",
            headers=Headers({"content-type": "text/markdown"}),
        )
    )
    assert (await FileManager(storage=storage).get(stored.id)).name == "项目 notes.md"


async def test_failed_content_write_publishes_no_metadata(
    in_memory_engine: AsyncEngine,
    storage: opendal.AsyncOperator,
) -> None:
    mocked_storage = Mock(wraps=storage)
    mocked_storage.open = AsyncMock(side_effect=OSError("storage full"))
    with pytest.raises(OSError, match="storage full"):
        await FileManager(storage=mocked_storage).write(
            UploadFile(BytesIO(b"contents"), filename="note")
        )
    async with async_session() as session:
        assert not await session.list(File)


async def test_failed_metadata_commit_removes_content(
    in_memory_engine: AsyncEngine,
    storage: opendal.AsyncOperator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    file_id = uuid7()
    monkeypatch.setattr("octomate.managers.files.uuid7", lambda: file_id)
    with monkeypatch.context() as patch:
        patch.setattr(
            AsyncSession, "commit", AsyncMock(side_effect=RuntimeError("commit failed"))
        )
        with pytest.raises(RuntimeError, match="commit failed"):
            await FileManager(storage=storage).write(
                UploadFile(BytesIO(b"contents"), filename="note")
            )

    with pytest.raises(opendal.exceptions.NotFound):
        await storage.read(file_id.hex)
    async with async_session() as session:
        assert not await session.list(File)


@pytest.mark.parametrize("failure", ["thumbnail", "commit"])
async def test_failed_write_with_thumbnail_cleans_up_new_objects(
    in_memory_engine: AsyncEngine,
    storage: opendal.AsyncOperator,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    owner = await a_user()
    original_id, thumbnail_id = uuid7(), uuid7()
    ids = iter((original_id, thumbnail_id))
    monkeypatch.setattr("octomate.managers.files.uuid7", ids.__next__)
    key = f"users/{owner.id.hex}/{thumbnail_id.hex}"
    if failure == "thumbnail":
        await storage.write(key, b"existing")
    else:
        monkeypatch.setattr(
            AsyncSession, "commit", AsyncMock(side_effect=RuntimeError("commit failed"))
        )
    with pytest.raises(FileExistsError if failure == "thumbnail" else RuntimeError):
        await FileManager(storage=storage).write(
            UploadFile(BytesIO(b"original"), filename="photo.png"),
            owner_id=owner.id,
            thumbnail=UploadFile(BytesIO(b"preview"), filename="preview.webp"),
        )
    assert not await storage.exists(f"users/{owner.id.hex}/{original_id.hex}")
    if failure == "thumbnail":
        assert await storage.read(key) == b"existing"
    else:
        assert not await storage.exists(key)
    async with async_session() as session:
        assert not await session.list(File)


async def test_failed_content_delete_retains_metadata(
    in_memory_engine: AsyncEngine,
    storage: opendal.AsyncOperator,
) -> None:
    files = FileManager(storage=storage)
    stored = await files.write(UploadFile(BytesIO(b"contents"), filename="note"))
    mocked_storage = Mock(wraps=storage)
    mocked_storage.delete = AsyncMock(side_effect=OSError("unavailable"))
    files.storage = mocked_storage
    with pytest.raises(OSError, match="unavailable"):
        await files.delete(stored.id)
    assert (await files.get(stored.id)).key == stored.key
    assert await files.read(stored.id) == b"contents"


async def test_delete_can_finish_after_content_is_already_gone(
    in_memory_engine: AsyncEngine, storage: opendal.AsyncOperator
) -> None:
    files = FileManager(storage=storage)
    stored = await files.write(UploadFile(BytesIO(b"contents"), filename="note"))
    await storage.delete(stored.key)
    await files.delete(stored.id)
    with pytest.raises(FileNotFoundError):
        await files.get(stored.id)


async def test_write_refuses_existing_key(
    in_memory_engine: AsyncEngine,
    storage: opendal.AsyncOperator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    file_id = uuid7()
    await storage.write(file_id.hex, b"original")
    monkeypatch.setattr("octomate.managers.files.uuid7", lambda: file_id)
    with pytest.raises(FileExistsError):
        await FileManager(storage=storage).write(
            UploadFile(BytesIO(b"replacement"), filename="note")
        )
    assert await storage.read(file_id.hex) == b"original"
    async with async_session() as session:
        assert not await session.list(File)


def test_storage_without_conditional_writes_is_rejected() -> None:
    storage = Mock(spec=opendal.AsyncOperator)
    storage.capability.return_value.write_with_if_not_exists = False
    with pytest.raises(ValueError, match="without overwriting"):
        FileManager(storage=storage)


async def test_missing_content_raises_file_not_found(
    in_memory_engine: AsyncEngine, storage: opendal.AsyncOperator
) -> None:
    files = FileManager(storage=storage)
    stored = await files.write(UploadFile(BytesIO(b"contents"), filename="note"))
    await storage.delete(stored.key)
    with pytest.raises(FileNotFoundError):
        await files.read(stored.id)


async def test_filesystem_survives_new_operator(
    in_memory_engine: AsyncEngine, tmp_path: Path
) -> None:
    root = str(tmp_path / "contents")
    original = FileManager(storage=opendal.AsyncOperator("fs", root=root))
    stored = await original.write(UploadFile(BytesIO(b"persistent"), filename="note"))
    restored = FileManager(storage=opendal.AsyncOperator("fs", root=root))
    assert await restored.read(stored.id) == b"persistent"


async def test_default_filesystem_root(
    in_memory_engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    files = FileManager()
    stored = await files.write(UploadFile(BytesIO(b"contents"), filename="note"))
    root = tmp_path / ".octomate" / "files"
    assert await AsyncPath(root).is_dir()
    assert await AsyncPath(root / stored.key).read_bytes() == b"contents"
