"""Artifact identities survive replacement and deletion of their stored content."""

from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import Literal

import opendal
import pytest
from arcanus import Relation
from fastapi import UploadFile
from pydantic import ValidationError
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.datastructures import Headers
from uuid_utils.compat import uuid7

from octomate.database import async_session
from octomate.managers.files import FileManager
from octomate.schemas.artifacts import (
    Artifact,
    ArtifactSourceAdapter,
    ArtifactVariantAdapter,
    DeletedArtifact,
    FileArtifact,
    HabitatArtifactSource,
    HtmlArtifact,
    McpAppArtifact,
    StoredArtifactSource,
)
from octomate.schemas.files import Png
from octomate.schemas.thread import ThreadArtifact
from octomate.schemas.user import UserProfile
from tests.support.managers import a_thread
from tests.support.users import a_user
from tests.tools.test_mcp_app_ledger import app_artifact as app_artifact


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/etc/passwd",
        "../secret",
        "a/../b",
        "a/./b",
        "a//b",
        "a/",
        ".",
        "..",
        "C:/secret",
        "C:secret",
        "a\\b",
        "a\x00b",
    ],
)
def test_habitat_source_rejects_non_relative_file_paths(path: str) -> None:
    with pytest.raises(ValidationError, match="relative_path"):
        HabitatArtifactSource(volume_id=uuid7(), relative_path=path)


def test_sources_roundtrip_without_accepting_caller_supplied_authority() -> None:
    sources = [
        HabitatArtifactSource(volume_id=uuid7(), relative_path="output/图表.png"),
        StoredArtifactSource(file_id=uuid7()),
    ]
    for source in sources:
        assert ArtifactSourceAdapter.validate_json(source.model_dump_json()) == source
        for key in ("owner_id", "conversation_id", "habitat_id", "host_path"):
            with pytest.raises(ValidationError, match="Extra inputs"):
                ArtifactSourceAdapter.validate_python(
                    {**source.model_dump(), key: "caller-selected"}
                )


@pytest.mark.parametrize("kind", ["file", "html"])
def test_live_file_artifacts_require_content_and_keep_identity_immutable(
    kind: Literal["file", "html"],
) -> None:
    artifact_type = FileArtifact if kind == "file" else HtmlArtifact
    artifact = artifact_type(owner_id=uuid7(), title="Result", file_id=uuid7())
    assert (
        ArtifactVariantAdapter.validate_json(artifact.model_dump_json()).model_dump()
        == artifact.model_dump()
    )
    for field in ("id", "owner_id", "kind"):
        with pytest.raises(ValidationError, match="frozen"):
            setattr(artifact, field, getattr(artifact, field))
    with pytest.raises(ValidationError, match="file_id"):
        ArtifactVariantAdapter.validate_python(
            {**artifact.model_dump(), "file_id": None}
        )
    with pytest.raises(ValidationError, match="title"):
        ArtifactVariantAdapter.validate_python({**artifact.model_dump(), "title": ""})


@pytest.mark.parametrize(
    ("kind", "media_type", "filename"),
    [
        ("file", "image/png", "图表.png"),
        ("file", "application/octet-stream", "result.bin"),
        ("html", "text/html", "index.html"),
    ],
)
async def test_file_artifacts_roundtrip_and_replace_content_without_changing_identity(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
    kind: Literal["file", "html"],
    media_type: str,
    filename: str,
) -> None:
    owner = await a_user()
    files = FileManager(
        storage=opendal.AsyncOperator("fs", root=str(tmp_path / "files"))
    )
    original = await files.write(
        UploadFile(
            BytesIO(b"original"),
            filename=filename,
            headers=Headers({"content-type": media_type}),
        ),
        owner_id=owner.id,
    )
    artifact_type = FileArtifact if kind == "file" else HtmlArtifact
    artifact = artifact_type(owner_id=owner.id, title="Original", file_id=original.id)
    async with async_session() as session:
        session.add(artifact)
        await session.commit()
    replacement = await files.write(
        UploadFile(
            BytesIO(b"replacement"),
            filename=filename,
            headers=Headers({"content-type": media_type}),
        ),
        owner_id=owner.id,
    )
    async with async_session() as session:
        stored = await session.get(Artifact, artifact.id)
        assert isinstance(stored, artifact_type)
        stored.title = "Updated"
        stored.file_id = replacement.id
        await session.commit()
    async with async_session() as session:
        stored = await session.get(Artifact, artifact.id)
        assert isinstance(stored, artifact_type)
        assert stored.id == artifact.id
        assert stored.owner_id == owner.id
        assert stored.created_at == artifact.created_at
        assert stored.title == "Updated"
        assert stored.file_id == replacement.id
    metadata = await files.get(replacement.id, owner_id=owner.id)
    assert metadata.name == filename
    assert metadata.media_type == media_type
    assert metadata.size == len(b"replacement")
    if media_type == "image/png":
        assert isinstance(metadata, Png)
    assert await files.read(original.id, owner_id=owner.id) == b"original"
    assert await files.read(replacement.id, owner_id=owner.id) == b"replacement"


@pytest.mark.parametrize("kind", ["file", "html", "mcp_app"])
async def test_tombstone_preserves_ledger_and_releases_content_references(
    app_artifact: McpAppArtifact,
    tmp_path: Path,
    kind: Literal["file", "html", "mcp_app"],
) -> None:
    files = FileManager(
        storage=opendal.AsyncOperator("fs", root=str(tmp_path / "files"))
    )
    original = await files.write(
        UploadFile(
            BytesIO(b"snapshot"),
            filename="result.html",
            headers=Headers({"content-type": "text/html"}),
        ),
        owner_id=app_artifact.owner_id,
    )
    artifact = (
        app_artifact
        if kind == "mcp_app"
        else (FileArtifact if kind == "file" else HtmlArtifact)(
            owner_id=app_artifact.owner_id, title="Result", file_id=original.id
        )
    )
    thread_id = await a_thread()
    sender = UserProfile(channel_tentacle_id="test", channel_user_id="agent")
    entry = ThreadArtifact(
        thread_id=thread_id,
        direction="outbound",
        actor_kind="agent",
        sender_id=sender.id,
        agent_tentacle_id="test",
        artifact_id=artifact.id,
        artifact=Relation(artifact),
    )
    async with async_session() as session:
        session.add(sender)
        session.add(entry)
        await session.commit()
    deleted_at = datetime.now(UTC)
    async with async_session() as session:
        await session.execute(
            update(Artifact)
            .where(Artifact["id"] == artifact.id)
            .execution_options(synchronize_session=False)
            .values(
                kind="deleted",
                deleted_at=deleted_at,
                file_id=None,
                mode=None,
                source=None,
                invocation=None,
            )
        )
        await session.commit()
    async with async_session() as session:
        tombstone = await session.get(Artifact, artifact.id)
        assert isinstance(tombstone, DeletedArtifact)
        assert tombstone.deleted_at == deleted_at
        assert tombstone.owner_id == artifact.owner_id
        assert tombstone.title == artifact.title
        assert tombstone.created_at == artifact.created_at
        assert set(tombstone.model_dump()) == {
            "id",
            "owner_id",
            "title",
            "created_at",
            "kind",
            "deleted_at",
        }
        saved_entry = await session.get(ThreadArtifact, entry.id)
        assert saved_entry is not None
        assert saved_entry.artifact_id == tombstone.id
        assert isinstance(await saved_entry.artifact, DeletedArtifact)
        assert (
            ArtifactVariantAdapter.validate_json(
                tombstone.model_dump_json()
            ).model_dump()
            == tombstone.model_dump()
        )
        assert await session.list(FileArtifact) == []
        assert await session.list(HtmlArtifact) == []
        assert await session.list(McpAppArtifact) == []
    await files.delete(original.id, owner_id=artifact.owner_id)
    async with async_session() as session:
        assert isinstance(await session.get(Artifact, artifact.id), DeletedArtifact)


def test_tombstone_requires_an_aware_deletion_time() -> None:
    payload = {"kind": "deleted", "owner_id": uuid7(), "title": "Removed"}
    with pytest.raises(ValidationError, match="deleted_at"):
        ArtifactVariantAdapter.validate_python(payload)
    with pytest.raises(ValidationError, match="timezone"):
        ArtifactVariantAdapter.validate_python(
            {**payload, "deleted_at": "2026-12-08T00:00:00"}
        )
    with pytest.raises(ValidationError, match="Extra inputs"):
        ArtifactVariantAdapter.validate_python(
            {**payload, "deleted_at": datetime.now(UTC), "file_id": uuid7()}
        )
