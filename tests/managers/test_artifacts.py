"""Owner-scoped CRUD for explicit artifact uploads."""

from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock

import opendal
import pytest
from arcanus.materia.sqlalchemy import AsyncSession
from fastapi import UploadFile
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.database import async_session
from octomate.managers.artifacts import ArtifactManager, ArtifactUnavailable
from octomate.managers.files import FileManager
from octomate.schemas.artifacts import (
    Artifact,
    CapturedMcpAppSource,
    FileArtifact,
    HtmlArtifact,
    McpAppArtifact,
)
from octomate.schemas.files import File
from octomate.schemas.mcp import McpAppResourceUI
from octomate.schemas.thread import ThreadArtifact
from octomate.schemas.user import User
from tests.support.users import a_user
from tests.tools.test_mcp_app_ledger import app_artifact as app_artifact
from tests.tools.test_mcp_app_ledger import app_entry as app_entry


@pytest.fixture
async def owner(in_memory_engine: AsyncEngine) -> User:
    return await a_user()


@pytest.fixture
def artifacts(tmp_path: Path) -> ArtifactManager:
    return Octomate(
        files=FileManager(
            storage=opendal.AsyncOperator("fs", root=str(tmp_path / "files"))
        )
    ).artifacts


@pytest.fixture
def upload() -> UploadFile:
    return UploadFile(
        BytesIO(b"<h1>original</h1>"),
        filename="result.txt",
    )


@pytest.mark.parametrize(
    ("filename", "media_type", "artifact_type"),
    [
        ("result.txt", "text/plain", FileArtifact),
        ("result.html", "text/html", HtmlArtifact),
        ("result.png", "image/png", FileArtifact),
    ],
)
async def test_upload_replacement_and_deletion(
    artifacts: ArtifactManager,
    owner: User,
    upload: UploadFile,
    filename: str,
    media_type: str,
    artifact_type: type[FileArtifact] | type[HtmlArtifact],
    tmp_path: Path,
) -> None:
    upload.filename = filename
    artifact = await artifacts.create(
        owner,
        title="First",
        file=upload,
    )
    assert isinstance(artifact, artifact_type)
    stored = await artifacts.files.get(artifact.file_id, owner_id=owner.id)
    assert stored.name == filename
    assert stored.media_type == media_type
    assert stored.size == len(b"<h1>original</h1>")
    if isinstance(artifact, FileArtifact):
        assert (await artifact.file).id == stored.id
    assert (
        len([path for path in (tmp_path / "files").rglob("*") if path.is_file()]) == 1
    )
    first_file = artifact.file_id
    updated = await artifacts.update(
        artifact.id,
        owner,
        title="Second",
        file=UploadFile(
            BytesIO(b"<h1>replacement</h1>"),
            filename=filename,
        ),
    )
    assert isinstance(updated, FileArtifact | HtmlArtifact)
    assert updated.file_id is not None
    assert updated.id == artifact.id
    assert updated.created_at == artifact.created_at
    assert updated.file_id != first_file
    if isinstance(updated, FileArtifact):
        assert (await updated.file).id == updated.file_id
    assert (await artifacts.get(artifact.id, owner)).title == "Second"
    with pytest.raises(FileNotFoundError):
        await artifacts.files.get(first_file, owner_id=owner.id)
    assert (
        await artifacts.files.read(updated.file_id, owner_id=owner.id)
        == b"<h1>replacement</h1>"
    )
    assert not await artifacts.files.storage.exists(stored.key)
    assert (
        len([path for path in (tmp_path / "files").rglob("*") if path.is_file()]) == 1
    )
    await artifacts.delete(artifact.id, owner)
    with pytest.raises(ArtifactUnavailable):
        await artifacts.get(artifact.id, owner)
    with pytest.raises(ArtifactUnavailable):
        await artifacts.update(artifact.id, owner, title="Resurrect")
    with pytest.raises(FileNotFoundError):
        await artifacts.files.get(updated.file_id, owner_id=owner.id)
    async with async_session() as session:
        assert await session.get(Artifact, artifact.id) is None
        assert await session.count(ThreadArtifact) == 0
    assert not any(path.is_file() for path in (tmp_path / "files").rglob("*"))


async def test_html_rejects_non_html_uploads_without_changing_content(
    artifacts: ArtifactManager,
    owner: User,
    upload: UploadFile,
    tmp_path: Path,
) -> None:
    invalid = UploadFile(BytesIO(b"binary"), filename="result.bin")
    upload.filename = "result.html"
    artifact = await artifacts.create(owner, title="Original", file=upload)
    with pytest.raises(ValueError, match="text/html"):
        await artifacts.update(artifact.id, owner, title="Invalid", file=invalid)
    retained = await artifacts.get(artifact.id, owner)
    assert isinstance(retained, HtmlArtifact)
    assert retained.file_id is not None
    assert retained.title == "Original"
    assert retained.file_id == artifact.file_id
    assert (
        await artifacts.files.read(retained.file_id, owner_id=owner.id)
        == b"<h1>original</h1>"
    )
    assert (
        len([path for path in (tmp_path / "files").rglob("*") if path.is_file()]) == 1
    )


@pytest.mark.parametrize("operation", ["create", "update"])
@pytest.mark.parametrize("content", [b"", b"\xff"])
async def test_invalid_html_preserves_existing_artifact_and_storage(
    artifacts: ArtifactManager,
    owner: User,
    tmp_path: Path,
    operation: str,
    content: bytes,
) -> None:
    original = await artifacts.create(
        owner,
        title="Original",
        file=UploadFile(BytesIO(b"<h1>original</h1>"), filename="original.html"),
    )
    invalid = UploadFile(BytesIO(content), filename="invalid.html")
    mutation = (
        artifacts.create(owner, title="Invalid", file=invalid)
        if operation == "create"
        else artifacts.update(original.id, owner, title="Invalid", file=invalid)
    )
    with pytest.raises(ValueError, match=r"HTML content must not be empty|utf-8"):
        await mutation
    retained = await artifacts.get(original.id, owner)
    assert isinstance(retained, HtmlArtifact)
    assert retained.title == "Original"
    assert retained.file_id == original.file_id
    assert (
        await artifacts.files.read(retained.file_id, owner_id=owner.id)
        == b"<h1>original</h1>"
    )
    async with async_session() as session:
        assert await session.count(Artifact) == 1
        assert await session.count(File) == 1
    assert (
        len([path for path in (tmp_path / "files").rglob("*") if path.is_file()]) == 1
    )


async def test_owner_scoping_and_pagination(
    artifacts: ArtifactManager, owner: User, upload: UploadFile
) -> None:
    other = await a_user("other")
    created = [
        await artifacts.create(owner, title=str(index), file=upload)
        for index in range(3)
    ]
    await artifacts.delete(created[1].id, owner)
    page = await artifacts.list(owner, limit=1)
    assert page.total == 2
    assert page.has_more
    assert [item.id for item in page.items] == [created[0].id]
    assert page.model_dump()["items"][0]["kind"] == "file"
    assert page.model_dump()["items"][0]["file_id"] == created[0].file_id
    next_page = await artifacts.list(owner, cursor=page.next_cursor, limit=1)
    assert [item.id for item in next_page.items] == [created[2].id]
    assert next_page.total == 2
    assert not next_page.has_more
    assert (await artifacts.list(other, cursor=page.next_cursor)).total == 0
    with pytest.raises(ArtifactUnavailable):
        await artifacts.get(created[0].id, other)
    with pytest.raises(ArtifactUnavailable):
        await artifacts.update(created[0].id, other, title="Stolen")
    with pytest.raises(ArtifactUnavailable):
        await artifacts.delete(created[0].id, other)
    other_artifact = await artifacts.create(other, title="Other upload", file=upload)
    assert other_artifact.file_id is not None
    assert (
        await artifacts.files.get(other_artifact.file_id, owner_id=other.id)
    ).owner_id == other.id
    assert (await artifacts.list(owner)).total == 2
    assert (await artifacts.list(other)).total == 1
    with pytest.raises(ValueError, match="page size"):
        await artifacts.list(owner, limit=101)


@pytest.mark.parametrize(
    ("query", "titles"),
    [
        ("  REPORT  ", {"Quarterly report 100%_done", "Quarterly report 100XYdone"}),
        ("METRICS", {"Dashboard"}),
        ("text/html", {"Dashboard"}),
        ("html", {"Dashboard"}),
        ("text/plain", {"Quarterly report 100%_done", "Quarterly report 100XYdone"}),
        ("100%_", {"Quarterly report 100%_done"}),
        ("budget_", {"Budget"}),
        ("payloadonlyneedle", set()),
    ],
)
async def test_search_matches_owned_metadata_only(
    artifacts: ArtifactManager,
    owner: User,
    monkeypatch: pytest.MonkeyPatch,
    query: str,
    titles: set[str],
) -> None:
    for title, filename in [
        ("Quarterly report 100%_done", "summary.txt"),
        ("Quarterly report 100XYdone", "other.txt"),
        ("Dashboard", "metrics.html"),
        ("Budget", "budget_2026.csv"),
    ]:
        await artifacts.create(
            owner,
            title=title,
            file=UploadFile(BytesIO(b"payloadonlyneedle"), filename=filename),
        )
    await artifacts.create(
        await a_user("other"),
        title=query,
        file=UploadFile(BytesIO(b"private"), filename="metrics.html"),
    )
    read = AsyncMock()
    monkeypatch.setattr(artifacts.files, "read", read)
    page = await artifacts.list(owner, query=query)
    assert {artifact.title for artifact in page.items} == titles
    assert page.total == len(titles)
    read.assert_not_awaited()


async def test_search_excludes_mcp_invocation_payloads(
    artifacts: ArtifactManager, app_artifact: McpAppArtifact
) -> None:
    app_artifact.title = "App metadata"
    app_artifact.invocation.arguments = {"marker": "payloadonlyneedle"}
    async with async_session() as session:
        session.add(app_artifact)
        await session.commit()
        owner = await session.get(User, app_artifact.owner_id)
    assert owner is not None
    assert (await artifacts.list(owner, query="metadata")).total == 1
    assert (await artifacts.list(owner, query="mcp_app")).total == 1
    assert (await artifacts.list(owner, query="payloadonlyneedle")).total == 0
    assert (await artifacts.list(owner, query="complete output")).total == 0


@pytest.mark.parametrize("operation", ["create", "update", "delete"])
async def test_commit_failure_retains_previous_state_and_removes_provisional_bytes(
    artifacts: ArtifactManager,
    owner: User,
    upload: UploadFile,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    artifact = await artifacts.create(owner, title="Original", file=upload)
    before = {path for path in (tmp_path / "files").rglob("*") if path.is_file()}
    with monkeypatch.context() as patch:
        patch.setattr(
            AsyncSession, "commit", AsyncMock(side_effect=RuntimeError("commit failed"))
        )
        if operation == "create":
            mutation = artifacts.create(owner, title="Failed", file=upload)
        elif operation == "update":
            mutation = artifacts.update(
                artifact.id,
                owner,
                title="Failed",
                file=upload,
            )
        else:
            mutation = artifacts.delete(artifact.id, owner)
        with pytest.raises(RuntimeError, match="commit failed"):
            await mutation
    retained = await artifacts.get(artifact.id, owner)
    assert isinstance(retained, FileArtifact)
    assert retained.file_id is not None
    assert retained.file_id == artifact.file_id
    assert retained.title == "Original"
    assert (
        await artifacts.files.read(retained.file_id, owner_id=owner.id)
        == b"<h1>original</h1>"
    )
    assert {
        path for path in (tmp_path / "files").rglob("*") if path.is_file()
    } == before
    assert (await artifacts.list(owner)).total == 1


@pytest.mark.parametrize("filename", ["result.txt", "result.html"])
async def test_file_reference_prevents_deleting_content_before_the_artifact(
    artifacts: ArtifactManager,
    owner: User,
    upload: UploadFile,
    filename: str,
) -> None:
    upload.filename = filename
    artifact = await artifacts.create(owner, title="Retained", file=upload)
    stored = await artifacts.files.get(artifact.file_id, owner_id=owner.id)
    with pytest.raises(IntegrityError, match="FOREIGN KEY"):
        await artifacts.files.delete(artifact.file_id, owner_id=owner.id)
    retained = await artifacts.get(artifact.id, owner)
    assert isinstance(retained, FileArtifact | HtmlArtifact)
    assert retained.file_id == stored.id
    assert (
        await artifacts.files.read(retained.file_id, owner_id=owner.id)
        == b"<h1>original</h1>"
    )
    await artifacts.delete(artifact.id, owner)
    async with async_session() as session:
        assert await session.get(Artifact, artifact.id) is None
    assert not await artifacts.files.storage.exists(stored.key)


@pytest.mark.parametrize("captured", [False, True])
async def test_mcp_app_title_and_deletion(
    artifacts: ArtifactManager,
    app_artifact: McpAppArtifact,
    captured: bool,
) -> None:
    async with async_session() as session:
        owner = await session.get(User, app_artifact.owner_id)
    assert owner is not None
    stored = await artifacts.files.write(
        UploadFile(BytesIO(b"html"), filename="app.html"), owner_id=owner.id
    )
    if captured:
        app_artifact.source = CapturedMcpAppSource(
            file_id=stored.id, ui=McpAppResourceUI()
        )
    async with async_session() as session:
        session.add(app_artifact)
        await session.commit()
    await artifacts.update(app_artifact.id, owner, title="Renamed")
    assert (await artifacts.get(app_artifact.id, owner)).title == "Renamed"
    with pytest.raises(ValueError, match="cannot be replaced"):
        await artifacts.update(
            app_artifact.id,
            owner,
            file=UploadFile(BytesIO(b"replacement"), filename="app.html"),
        )
    await artifacts.delete(app_artifact.id, owner)
    async with async_session() as session:
        assert await session.get(Artifact, app_artifact.id) is None
    if captured:
        with pytest.raises(FileNotFoundError):
            await artifacts.files.get(stored.id, owner_id=owner.id)
    else:
        assert await artifacts.files.read(stored.id, owner_id=owner.id) == b"html"


async def test_existing_ledger_reference_still_prevents_deletion(
    artifacts: ArtifactManager,
    app_artifact: McpAppArtifact,
    app_entry: ThreadArtifact,
) -> None:
    async with async_session() as session:
        session.add(app_entry)
        await session.commit()
        owner = await session.get(User, app_artifact.owner_id)
    assert owner is not None
    with pytest.raises(IntegrityError, match="FOREIGN KEY"):
        await artifacts.delete(app_artifact.id, owner)
    assert (await artifacts.get(app_artifact.id, owner)).id == app_artifact.id


@pytest.mark.parametrize("operation", ["update", "delete"])
async def test_cleanup_failure_propagates_after_committing_the_artifact_change(
    artifacts: ArtifactManager,
    owner: User,
    upload: UploadFile,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    artifact = await artifacts.create(owner, title="Original", file=upload)
    monkeypatch.setattr(
        artifacts.files, "delete", AsyncMock(side_effect=OSError("cleanup failed"))
    )
    mutation = (
        artifacts.update(artifact.id, owner, file=upload)
        if operation == "update"
        else artifacts.delete(artifact.id, owner)
    )
    with pytest.raises(OSError, match="cleanup failed"):
        await mutation
    async with async_session() as session:
        stored = await session.get(Artifact, artifact.id)
    if operation == "delete":
        assert stored is None
    else:
        assert isinstance(stored, FileArtifact)
        assert stored.file_id is not None
        assert stored.file_id != artifact.file_id
        assert (
            await artifacts.files.read(stored.file_id, owner_id=owner.id)
            == b"<h1>original</h1>"
        )
    assert artifact.file_id is not None
    assert (
        await artifacts.files.read(artifact.file_id, owner_id=owner.id)
        == b"<h1>original</h1>"
    )
