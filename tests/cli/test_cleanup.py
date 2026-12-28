"""Offline cleanup against disposable SQLite and OpenDAL storage."""

import asyncio
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from uuid import UUID

import httpx2
import pytest
from fastapi import UploadFile
from octomate_cli.deployment import backup_database
from octomate_cli.main import app
from pydantic_ai.messages import ModelRequest, UserPromptPart
from sqlalchemy.ext.asyncio import AsyncEngine
from typer.testing import CliRunner

from octomate.config import FileConfig
from octomate.config.database import database_settings
from octomate.database import async_session
from octomate.managers.conversation import ConversationManager
from octomate.managers.files import FileManager
from octomate.managers.skills import SkillManager
from octomate.schemas.artifacts import McpAppArtifact
from octomate.schemas.files import File
from octomate.schemas.segments import FileSegment, StoredFileData
from octomate.schemas.thread import ThreadMessage
from octomate.server import single_replica
from tests.support.managers import THREAD_OWNER_ID, a_thread
from tests.support.users import a_user, an_owned_profile


@pytest.fixture
def files(
    in_memory_engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> FileManager:
    monkeypatch.setattr(database_settings, "db_url", str(in_memory_engine.url))
    monkeypatch.setenv("OCTOMATE_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("OCTOMATE_DEPLOYMENT_ROOT", str(tmp_path))
    return FileManager()


async def cleanup(*args: str, code: int = 0) -> str:
    result = await asyncio.to_thread(
        CliRunner().invoke, app, ["service", "cleanup", *args]
    )
    assert result.exit_code == code, (result.output, result.exception)
    return result.output


async def expire(*ids: UUID) -> None:
    async with async_session() as session:
        for file_id in ids:
            file = await session.get(File, file_id)
            assert file is not None
            assert file.expires_at is not None
            file.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()


async def test_cleanup_rechecks_ledger_and_service_lock(files: FileManager) -> None:
    owner = await a_user()
    attachment = await files.store_attachment(
        UploadFile(BytesIO(b"data"), filename="private.txt"), owner_id=owner.id
    )
    abandoned = await files.write(
        UploadFile(BytesIO(b"image"), filename="file.png"),
        owner_id=owner.id,
        thumbnail=UploadFile(BytesIO(b"small"), filename="preview.webp"),
    )
    assert attachment.expires_at == attachment.created_at + timedelta(days=30)
    assert "0 candidates" in await cleanup()
    await expire(attachment.id, abandoned.id)
    preview = await cleanup()
    assert "2 candidates, 14 bytes" in preview
    assert str(attachment.id) in preview
    assert "private.txt" not in preview
    assert await files.read(abandoned.id, owner_id=owner.id) == b"image"
    with single_replica():
        assert "already using" in await cleanup("--apply", code=1)

    sender = an_owned_profile(user=owner)
    thread_id = await a_thread()
    async with async_session() as session:
        session.add(sender)
        await session.flush()
        session.add(
            ThreadMessage(
                thread_id=thread_id,
                direction="inbound",
                actor_kind="human",
                sender_id=sender.id,
                segments=[FileSegment(data=StoredFileData(file_id=attachment.id))],
            )
        )
        await session.commit()

    assert "Deleted 1" in await cleanup("--apply")
    assert await files.read(attachment.id, owner_id=owner.id) == b"data"
    assert not await files.storage.exists(abandoned.key)
    assert abandoned.thumbnail_id is not None
    with pytest.raises(FileNotFoundError):
        await files.get(abandoned.thumbnail_id, owner_id=owner.id)
    assert "0 candidates" in await cleanup("--apply")


async def test_cleanup_protects_shared_thumbnails_and_native_references(
    files: FileManager,
) -> None:
    manager = ConversationManager(files=files)
    conversation = await manager.ensure(await a_thread(), agent_tentacle_id="codex")
    image = await files.write(
        UploadFile(BytesIO(b"image"), filename="a.png"),
        owner_id=THREAD_OWNER_ID,
        thumbnail=UploadFile(BytesIO(b"small"), filename="a.webp"),
    )
    native = await files.write(
        UploadFile(BytesIO(b"native"), filename="b.png"), owner_id=THREAD_OWNER_ID
    )
    html = await files.write(
        UploadFile(BytesIO(b"app"), filename="app.html"), owner_id=THREAD_OWNER_ID
    )
    await expire(image.id, native.id, html.id)
    await manager.record_agent_run(
        conversation,
        run_id="native",
        messages=[
            ModelRequest(
                parts=[UserPromptPart(content="question")],
                run_id="native",
                metadata={"attachment_ids": [str(native.id)]},
            )
        ],
    )
    async with async_session() as session:
        shared = await session.get(File, native.id)
        assert shared is not None
        shared.thumbnail_id = image.thumbnail_id
        session.add(
            McpAppArtifact.model_validate(
                {
                    "title": "Saved app",
                    "owner_id": THREAD_OWNER_ID,
                    "source": {"kind": "captured", "file_id": html.id, "ui": {}},
                    "invocation": {
                        "provider_name": "test",
                        "resource_uri": "ui://test/app",
                        "arguments": {},
                        "result": {"content": []},
                    },
                }
            )
        )
        await session.commit()
    assert "0 candidates" in await cleanup("--apply")
    async with async_session() as session:
        shared = await session.get(File, native.id)
        assert shared is not None
        shared.thumbnail_id = None
        await session.commit()
    assert "Deleted 1" in await cleanup("--apply")
    assert await files.read(native.id, owner_id=THREAD_OWNER_ID) == b"native"
    assert await files.read(html.id, owner_id=THREAD_OWNER_ID) == b"app"


async def test_cleanup_keeps_installed_skill_files(files: FileManager) -> None:
    owner = await a_user()
    async with httpx2.AsyncClient() as client:
        skills = SkillManager(files=files, http_client=client)
        pack = await skills.install_files(
            owner.id,
            {
                "SKILL.md": "---\nname: review\ndescription: Review code.\n---\nRead changes."
            },
            "utf-8",
        )
    [skill] = pack.skills
    manifest = skill.files["SKILL.md"]
    async with async_session() as session:
        stored = await session.get(File, manifest.id)
        assert stored is not None
        stored.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    assert "0 candidates" in await cleanup("--apply")
    assert await files.storage.exists(manifest.key)


async def test_cleanup_ignores_old_snapshots_and_finishes_interrupted_delete(
    files: FileManager, tmp_path: Path
) -> None:
    owner = await a_user()
    expired = await files.write(
        UploadFile(BytesIO(b"backup"), filename="saved"), owner_id=owner.id
    )
    assert backup_database(tmp_path / "octomate-test.db").backup is not None
    lost = await files.write(
        UploadFile(BytesIO(b"x"), filename="lost"), owner_id=owner.id
    )
    await expire(expired.id, lost.id)
    await files.storage.delete(lost.key)
    assert "2 candidates, 7 bytes" in await cleanup("--apply")
    assert not await files.storage.exists(expired.key)
    with pytest.raises(FileNotFoundError):
        await files.get(lost.id, owner_id=owner.id)


async def test_cleanup_retries_only_failed_deletes_on_next_run(
    files: FileManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await a_user()
    first = await files.write(
        UploadFile(BytesIO(b"first"), filename="first"), owner_id=owner.id
    )
    second = await files.write(
        UploadFile(BytesIO(b"second"), filename="second"), owner_id=owner.id
    )
    await expire(first.id, second.id)
    delete = FileManager.delete
    started = asyncio.Barrier(2)

    async def fail_first(
        self: FileManager, file_id: UUID, *, owner_id: UUID | None = None
    ) -> None:
        await asyncio.wait_for(started.wait(), timeout=2)
        if file_id == first.id:
            raise OSError("unavailable")
        await delete(self, file_id, owner_id=owner_id)

    with monkeypatch.context() as patch:
        patch.setattr(FileManager, "delete", fail_first)
        result = await cleanup("--apply")
    assert f"Failed to delete {first.id}" in result
    assert "Deleted 1 file" in result
    assert "Left 1 for the next cleanup" in result
    assert await files.storage.exists(first.key)
    assert not await files.storage.exists(second.key)

    assert "Deleted 1 file" in await cleanup("--apply")
    assert not await files.storage.exists(first.key)


async def test_cleanup_streams_all_partitions(
    files: FileManager, in_memory_engine: AsyncEngine
) -> None:
    owner = await a_user()
    async with asyncio.TaskGroup() as group:
        uploads = [
            group.create_task(
                files.write(
                    UploadFile(BytesIO(b"ab"), filename="file"), owner_id=owner.id
                )
            )
            for _ in range(101)
        ]
    ids = {upload.result().id for upload in uploads}
    await expire(*ids)
    # Concurrent uploads bound the pool queue to pytest's loop. The CLI runs its own.
    await in_memory_engine.dispose()

    preview = await cleanup()
    assert "101 candidates, 202 bytes" in preview
    assert all(str(file_id) in preview for file_id in ids)
    assert "Deleted 101 files" in await cleanup("--apply")
    assert "0 candidates" in await cleanup()


async def test_cleanup_preserves_resumable_transcript(files: FileManager) -> None:
    files.config = FileConfig(unreferenced_retention=timedelta(days=7))
    manager = ConversationManager(files=files)
    conversation = await manager.ensure(await a_thread(), agent_tentacle_id="codex")
    old = await manager.store_transcript(
        UploadFile(BytesIO(b"old\n"), filename="old.jsonl"),
        0,
        conversation=conversation,
        owner_id=THREAD_OWNER_ID,
    )
    conversation = await manager.get(conversation.id)
    replaced_at = datetime.now(UTC)
    current = await manager.store_transcript(
        UploadFile(BytesIO(b"new\n"), filename="new.jsonl"),
        0,
        conversation=conversation,
        owner_id=THREAD_OWNER_ID,
        replace=True,
    )
    displaced = await files.get(old.id, owner_id=THREAD_OWNER_ID)
    assert displaced.expires_at is not None
    assert (
        replaced_at + timedelta(days=7)
        <= displaced.expires_at
        <= datetime.now(UTC) + timedelta(days=7)
    )
    assert current.expires_at is not None
    assert current.expires_at >= current.created_at + timedelta(days=30)
    assert "0 candidates" in await cleanup()
    await expire(old.id, current.id)
    assert old.compressed_size == (await files.storage.stat(old.key)).content_length
    assert f"1 candidates, {old.compressed_size} bytes" in await cleanup()
    assert "Deleted 1" in await cleanup("--apply")
    assert not await files.storage.exists(old.key)
    conversation = await manager.get(conversation.id)
    unchanged = await manager.store_transcript(
        UploadFile(BytesIO(), filename="new.jsonl"),
        current.size,
        conversation=conversation,
        owner_id=THREAD_OWNER_ID,
    )
    assert unchanged.expires_at is not None
    assert unchanged.expires_at < datetime.now(UTC)
    appended_at = datetime.now(UTC)
    updated = await manager.store_transcript(
        UploadFile(BytesIO(b"more\n"), filename="new.jsonl"),
        current.size,
        conversation=conversation,
        owner_id=THREAD_OWNER_ID,
    )
    assert updated.expires_at is not None
    assert updated.expires_at >= appended_at + timedelta(days=30)
    assert "0 candidates" in await cleanup("--include-transcripts")
    assert await files.read(current.id, owner_id=THREAD_OWNER_ID) == b"new\nmore\n"


async def test_cleanup_keeps_undated_or_attached_transcripts(
    files: FileManager,
) -> None:
    manager = ConversationManager(files=files)
    conversation = await manager.ensure(await a_thread(), agent_tentacle_id="codex")
    transcript = await manager.store_transcript(
        UploadFile(BytesIO(b"old\n"), filename="session.jsonl"),
        0,
        conversation=conversation,
        owner_id=THREAD_OWNER_ID,
    )
    async with async_session() as session:
        stored = await session.get(File, transcript.id)
        assert stored is not None
        stored.expires_at = None
        await session.commit()
    assert "0 candidates" in await cleanup("--include-transcripts", "--apply")

    await manager.store_transcript(
        UploadFile(BytesIO(b"more\n"), filename="session.jsonl"),
        transcript.size,
        conversation=conversation,
        owner_id=THREAD_OWNER_ID,
    )
    await expire(transcript.id)
    await manager.record_agent_run(
        conversation,
        run_id="attached",
        messages=[
            ModelRequest(
                parts=[UserPromptPart(content="attached transcript")],
                run_id="attached",
                metadata={"attachment_ids": [str(transcript.id)]},
            )
        ],
    )
    assert "0 candidates" in await cleanup("--include-transcripts", "--apply")
    assert await files.storage.exists(transcript.key)


async def test_cleanup_can_expire_a_transcript_without_losing_history(
    files: FileManager,
) -> None:
    files.config = FileConfig(transcript_retention=timedelta(days=3))
    manager = ConversationManager(files=files)
    conversation = await manager.ensure(await a_thread(), agent_tentacle_id="codex")
    await manager.record_external_run(
        conversation,
        run_id="turn",
        native_session_id="session",
        messages=[
            ModelRequest(
                parts=[UserPromptPart(content="searchable")],
                conversation_id=str(conversation.id),
                run_id="turn",
            )
        ],
        end_offset=4,
    )
    [original] = await manager.search_messages(conversation.id, "searchable")
    transcript = await manager.store_transcript(
        UploadFile(BytesIO(b"old\n"), filename="session.jsonl"),
        0,
        conversation=conversation,
        owner_id=THREAD_OWNER_ID,
    )
    assert transcript.expires_at is not None
    assert (
        transcript.created_at + timedelta(days=3)
        <= transcript.expires_at
        <= datetime.now(UTC) + timedelta(days=3)
    )
    await expire(transcript.id)
    assert "0 candidates" in await cleanup("--apply")
    assert str(transcript.id) in await cleanup("--include-transcripts")
    assert await files.storage.exists(transcript.key)
    assert "Deleted 1" in await cleanup("--include-transcripts", "--apply")
    assert not await files.storage.exists(transcript.key)
    restored = await manager.get(conversation.id)
    assert restored.transcript_file_id is None
    assert restored.external_id == "session"
    assert restored.native_run_ids == {"turn"}
    [hit] = await manager.search_messages(restored.id, "searchable")
    assert hit.id == original.id
    offsets = await manager.transcript_offsets(
        restored, owner_id=THREAD_OWNER_ID, provider=files.provider
    )
    assert offsets.offsets == {restored.id: 0}
