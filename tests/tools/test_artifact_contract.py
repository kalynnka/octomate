"""File artifacts require uploaded content and retain identity on replacement."""

from io import BytesIO
from pathlib import Path
from typing import Literal

import opendal
import pytest
from fastapi import UploadFile
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.datastructures import Headers
from uuid_utils.compat import uuid7

from octomate.database import async_session
from octomate.managers.files import FileManager
from octomate.schemas.artifacts import (
    Artifact,
    ArtifactVariantAdapter,
    FileArtifact,
    HtmlArtifact,
)
from octomate.schemas.files import Png
from tests.support.users import a_user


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
        if isinstance(stored, FileArtifact):
            linked = await stored.file
            assert linked is not None
            assert linked.id == replacement.id
            assert linked.media_type == media_type
            if media_type == "image/png":
                assert isinstance(linked, Png)
            assert "file" not in stored.model_dump()
    metadata = await files.get(replacement.id, owner_id=owner.id)
    assert metadata.name == filename
    assert metadata.media_type == media_type
    assert metadata.size == len(b"replacement")
    if media_type == "image/png":
        assert isinstance(metadata, Png)
    assert await files.read(original.id, owner_id=owner.id) == b"original"
    assert await files.read(replacement.id, owner_id=owner.id) == b"replacement"
