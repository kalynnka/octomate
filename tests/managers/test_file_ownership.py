"""File identity alone never grants access outside the authenticated owner's scope."""

import asyncio
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import opendal
import pytest
from arcanus.materia.sqlalchemy import AsyncSession
from fastapi import UploadFile
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.datastructures import Headers
from uuid_utils.compat import uuid7

from octomate.database import async_session
from octomate.managers.files import FileManager
from octomate.schemas.files import Jsonl
from octomate.schemas.user import User


@pytest.fixture
async def owners(in_memory_engine: AsyncEngine) -> tuple[User, User]:
    alice, bob = User(username="alice"), User(username="bob")
    async with async_session() as session:
        session.add_all([alice, bob])
        await session.commit()
    return alice, bob


@pytest.fixture
def storage(tmp_path: Path) -> opendal.AsyncOperator:
    return opendal.AsyncOperator("fs", root=str(tmp_path / "contents"))


async def test_owned_transcript_round_trip(
    owners: tuple[User, User], storage: opendal.AsyncOperator
) -> None:
    alice, bob = owners
    files = FileManager(storage=storage)
    stored = await files.write(
        UploadFile(
            BytesIO(b'{"session":"native"}\n'),
            filename="rollout.jsonl",
            headers=Headers({"content-type": "application/jsonl"}),
        ),
        owner_id=alice.id,
    )
    other = await files.write(
        UploadFile(BytesIO(b"another transcript"), filename="rollout.jsonl"),
        owner_id=bob.id,
    )

    reloaded = await FileManager(storage=storage).get(stored.id, owner_id=alice.id)
    assert isinstance(reloaded, Jsonl)
    assert reloaded.owner_id == alice.id
    assert reloaded.key == f"users/{alice.id.hex}/{stored.id.hex}"
    assert other.key == f"users/{bob.id.hex}/{other.id.hex}"
    assert reloaded.name == "rollout.jsonl"
    assert await files.read(stored.id, owner_id=alice.id) == b'{"session":"native"}\n'
    assert await storage.read(reloaded.key) == b'{"session":"native"}\n'
    await files.delete(stored.id, owner_id=alice.id)
    with pytest.raises(FileNotFoundError):
        await files.get(stored.id, owner_id=alice.id)
    with pytest.raises(opendal.exceptions.NotFound):
        await storage.read(stored.key)
    assert await files.read(other.id, owner_id=bob.id) == b"another transcript"


async def test_identical_uploads_share_only_within_owner_and_provider(
    owners: tuple[User, User], storage: opendal.AsyncOperator
) -> None:
    alice, bob = owners
    files = FileManager(storage=storage)
    data = b"same bytes"
    async with asyncio.TaskGroup() as group:
        tasks = [
            group.create_task(
                files.write(UploadFile(BytesIO(data), filename=name), owner_id=user.id)
            )
            for user, name in [
                (alice, "notes.txt"),
                (alice, "copy.bin"),
                (bob, "notes.txt"),
            ]
        ]
    first, second, other = [task.result() for task in tasks]
    remote = await FileManager(storage=storage, provider="s3").write(
        UploadFile(BytesIO(data), filename="notes.txt"), owner_id=alice.id
    )
    assert first.id != second.id
    assert first.key == second.key
    assert len({first.key, other.key, remote.key}) == 3
    assert "sha256" not in first.model_dump()
    assert (await files.get(second.id, owner_id=alice.id)).name == "copy.bin"
    await files.delete(first.id, owner_id=alice.id)
    assert await files.read(second.id, owner_id=alice.id) == data
    await files.delete(second.id, owner_id=alice.id)
    assert not await storage.exists(first.key)
    assert await files.read(other.id, owner_id=bob.id) == data
    assert await storage.read(remote.key) == data


async def test_duplicate_upload_inserts_the_final_key(
    owners: tuple[User, User],
    storage: opendal.AsyncOperator,
    in_memory_engine: AsyncEngine,
) -> None:
    alice, _ = owners
    files = FileManager(storage=storage)
    original = await files.write(
        UploadFile(BytesIO(b"same"), filename="first"), owner_id=alice.id
    )
    queries = Mock()
    event.listen(in_memory_engine.sync_engine, "before_cursor_execute", queries)
    try:
        duplicate = await files.write(
            UploadFile(BytesIO(b"same"), filename="second"), owner_id=alice.id
        )
    finally:
        event.remove(in_memory_engine.sync_engine, "before_cursor_execute", queries)

    statements = [call.args[2] for call in queries.call_args_list]
    assert duplicate.key == original.key
    assert [sql.split()[0] for sql in statements] == ["BEGIN", "SELECT", "INSERT"]
    assert statements[0] == "BEGIN IMMEDIATE"


async def test_append_separates_shared_content(
    owners: tuple[User, User], storage: opendal.AsyncOperator
) -> None:
    alice, _ = owners
    files = FileManager(storage=storage)
    first, second = [
        await files.write(UploadFile(BytesIO(b"abc"), filename=name), owner_id=alice.id)
        for name in ("first", "second")
    ]
    assert first.key == second.key
    updated = await files.append(first.id, BytesIO(b"d"), offset=3, owner_id=alice.id)
    assert updated.key != second.key
    assert await files.read(first.id, owner_id=alice.id) == b"abcd"
    assert await files.read(second.id, owner_id=alice.id) == b"abc"
    await files.delete(second.id, owner_id=alice.id)
    assert not await storage.exists(second.key)
    assert await files.read(first.id, owner_id=alice.id) == b"abcd"


async def test_failed_duplicate_commit_preserves_original_and_thumbnail(
    owners: tuple[User, User],
    storage: opendal.AsyncOperator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alice, _ = owners
    files = FileManager(storage=storage)
    first = await files.write(
        UploadFile(BytesIO(b"original"), filename="a.pdf"),
        owner_id=alice.id,
        thumbnail=UploadFile(BytesIO(b"preview"), filename="a.webp"),
    )
    assert first.thumbnail_id is not None
    monkeypatch.setattr(
        AsyncSession, "commit", AsyncMock(side_effect=RuntimeError("failed"))
    )
    with pytest.raises(RuntimeError, match="failed"):
        await files.write(
            UploadFile(BytesIO(b"original"), filename="b.pdf"),
            owner_id=alice.id,
            thumbnail=UploadFile(BytesIO(b"preview"), filename="b.webp"),
        )
    assert await files.read(first.id, owner_id=alice.id) == b"original"
    assert await files.read(first.thumbnail_id, owner_id=alice.id) == b"preview"


@pytest.mark.parametrize("use_other_owner", [False, True])
async def test_owned_file_is_inaccessible_outside_owner_scope(
    owners: tuple[User, User],
    storage: opendal.AsyncOperator,
    use_other_owner: bool,
) -> None:
    alice, bob = owners
    files = FileManager(storage=storage)
    stored = await files.write(
        UploadFile(BytesIO(b"private"), filename="rollout.jsonl"), owner_id=alice.id
    )
    owner_id = bob.id if use_other_owner else None
    backend = Mock(wraps=storage)
    backend.read = AsyncMock()
    backend.delete = AsyncMock()
    scoped = FileManager(storage=backend)

    with pytest.raises(FileNotFoundError):
        await scoped.get(stored.id, owner_id=owner_id)
    with pytest.raises(FileNotFoundError):
        await scoped.read(stored.id, owner_id=owner_id)
    with pytest.raises(FileNotFoundError):
        async with scoped.copy(stored.id, owner_id=owner_id):
            pytest.fail("A different owner must not copy this file")
    with pytest.raises(FileNotFoundError):
        async with scoped.partial_copy(stored.id, end=3, owner_id=owner_id):
            pytest.fail("A different owner must not partially copy this file")
    with pytest.raises(FileNotFoundError):
        await scoped.delete(stored.id, owner_id=owner_id)

    backend.read.assert_not_awaited()
    backend.delete.assert_not_awaited()
    assert await files.read(stored.id, owner_id=alice.id) == b"private"


async def test_service_files_are_not_visible_in_user_scope(
    owners: tuple[User, User], storage: opendal.AsyncOperator
) -> None:
    alice, _ = owners
    files = FileManager(storage=storage)
    stored = await files.write(UploadFile(BytesIO(b"service"), filename="internal.txt"))

    assert stored.owner_id is None
    assert stored.key == stored.id.hex
    with pytest.raises(FileNotFoundError):
        await files.get(stored.id, owner_id=alice.id)
    with pytest.raises(FileNotFoundError):
        await files.read(stored.id, owner_id=alice.id)
    with pytest.raises(FileNotFoundError):
        async with files.copy(stored.id, owner_id=alice.id):
            pytest.fail("A user must not copy an unowned service file")
    with pytest.raises(FileNotFoundError):
        async with files.partial_copy(stored.id, end=3, owner_id=alice.id):
            pytest.fail("A user must not partially copy an unowned service file")
    with pytest.raises(FileNotFoundError):
        await files.delete(stored.id, owner_id=alice.id)
    assert await files.read(stored.id) == b"service"


async def test_missing_owner_leaves_no_content(
    in_memory_engine: AsyncEngine,
    storage: opendal.AsyncOperator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    file_id, owner_id = uuid7(), uuid7()
    monkeypatch.setattr("octomate.managers.files.uuid7", lambda: file_id)
    files = FileManager(storage=storage)

    with pytest.raises(IntegrityError, match="FOREIGN KEY"):
        await files.write(
            UploadFile(BytesIO(b"private"), filename="rollout.jsonl"), owner_id=owner_id
        )

    with pytest.raises(opendal.exceptions.NotFound):
        await storage.read(f"users/{owner_id.hex}/{file_id.hex}")
    with pytest.raises(FileNotFoundError):
        await files.get(file_id, owner_id=owner_id)


async def test_owner_deletion_cannot_turn_private_files_into_service_files(
    owners: tuple[User, User], storage: opendal.AsyncOperator
) -> None:
    alice, _ = owners
    files = FileManager(storage=storage)
    stored = await files.write(
        UploadFile(BytesIO(b"private"), filename="rollout.jsonl"), owner_id=alice.id
    )

    async with async_session() as session:
        owner = await session.one(User, expressions=[User["id"] == alice.id])
        await session.delete(owner)
        with pytest.raises(IntegrityError, match="FOREIGN KEY"):
            await session.commit()

    assert await files.read(stored.id, owner_id=alice.id) == b"private"
    with pytest.raises(FileNotFoundError):
        await files.read(stored.id)
