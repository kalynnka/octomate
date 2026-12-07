"""Owner-bound project metadata changes preserve repositories and thread bindings."""

from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate.database import async_session
from octomate.managers.files import FileManager
from octomate.managers.project import ProjectManager
from octomate.managers.storages import HostStorageManager
from octomate.managers.thread import ThreadManager
from octomate.managers.user import UserManager
from octomate.managers.volumes import VolumeManager
from octomate.nerve import Nerve
from octomate.schemas.project import Project, ProjectMetadata
from octomate.schemas.thread import ThreadKey
from tests.support.managers import a_project
from tests.support.users import a_user


@pytest.fixture
async def projects(in_memory_engine: AsyncEngine, tmp_path: Path) -> ProjectManager:
    return ProjectManager(
        volumes=VolumeManager(host_storage=HostStorageManager(tmp_path))
    )


@pytest.fixture
async def project(projects: ProjectManager) -> Project:
    owner = await a_user()
    return await projects.create(
        owner.id, name="repository", description="Original description"
    )


@pytest.mark.parametrize("update_source", [Project, ProjectMetadata])
async def test_rename_preserves_storage_history_and_variant(
    projects: ProjectManager, project: Project, update_source: type[ProjectMetadata]
) -> None:

    volume = await project.volume
    updated = await projects.update(
        project.owner_id,
        project.id,
        update_source.Update.model_validate({"name": "  renamed  "}),
    )
    stored = await projects.get(project.owner_id, project_id=project.id)
    assert stored is not None
    assert stored.name == updated.name == "renamed"
    assert stored.description == project.description
    assert stored.root == project.root
    assert stored.volume_id == volume.id
    assert (await stored.volume).storage.path == volume.storage.path

    assert type(stored) is type(project)


@pytest.mark.parametrize("update_source", [Project, ProjectMetadata])
async def test_partial_update_distinguishes_omitted_description_from_null(
    projects: ProjectManager, project: Project, update_source: type[ProjectMetadata]
) -> None:
    unchanged = await projects.update(
        project.owner_id, project.id, update_source.Update()
    )
    assert unchanged.description == "Original description"
    updated = await projects.update(
        project.owner_id,
        project.id,
        update_source.Update.model_validate({"description": "Updated description"}),
    )
    assert updated.description == "Updated description"
    cleared = await projects.update(
        project.owner_id,
        project.id,
        update_source.Update.model_validate({"description": None}),
    )
    assert cleared.description is None
    assert cleared.name == project.name
    assert cleared.enabled


async def test_archive_and_restore_preserve_work_and_control_new_bindings(
    projects: ProjectManager, project: Project
) -> None:
    work = project.root / "uncommitted.txt"
    work.write_text("keep this work")

    threads = ThreadManager(
        files=FileManager(), projects=projects, users=UserManager(), nerve=Nerve()
    )
    existing = await threads.ensure(
        ThreadKey(channel_tentacle_id="test", chat_type="thread", chat_id="existing"),
        project=project,
        owner_id=project.owner_id,
    )
    await projects.update(
        project.owner_id,
        project.id,
        type(project).Update.model_validate({"enabled": False}),
    )
    assert not await projects.list(project.owner_id, enabled=True)
    assert await projects.resolve(project.owner_id, project.root) is None
    retained = await threads.get(existing.id)
    assert retained is not None
    assert retained.project_id == project.id
    assert work.read_text() == "keep this work"

    key = ThreadKey(channel_tentacle_id="test", chat_type="thread", chat_id="new")
    with pytest.raises(FileNotFoundError, match="Project not found"):
        await threads.ensure(key, project=project, owner_id=project.owner_id)
    restored = await projects.update(
        project.owner_id,
        project.id,
        type(project).Update.model_validate({"enabled": True}),
    )
    assert restored.root == project.root
    assert work.read_text() == "keep this work"
    new = await threads.ensure(key, project=restored, owner_id=project.owner_id)
    assert new.project_id == project.id
    assert [
        item.id for item in await projects.list(project.owner_id, enabled=True)
    ] == [project.id]


async def test_rename_uniqueness_is_owner_scoped_and_atomic(
    projects: ProjectManager, project: Project, tmp_path: Path
) -> None:
    other = await a_user("other")
    duplicate = a_project(
        tmp_path / "duplicate", owner_id=project.owner_id, name="taken"
    )
    foreign = a_project(tmp_path / "foreign", owner_id=other.id, name="other-name")
    async with async_session() as session:
        session.add(duplicate)
        session.add(foreign)
        await session.commit()
    with pytest.raises(IntegrityError, match="UNIQUE"):
        await projects.update(
            project.owner_id,
            project.id,
            type(project).Update.model_validate(
                {"name": " taken ", "description": "lost"}
            ),
        )
    stored = await projects.get(project.owner_id, project_id=project.id)
    assert stored is not None
    assert stored.name == project.name
    assert stored.description == project.description
    updated = await projects.update(
        project.owner_id,
        project.id,
        type(project).Update.model_validate({"name": foreign.name}),
    )
    assert updated.name == foreign.name
    repeated = await projects.update(
        project.owner_id,
        project.id,
        type(project).Update.model_validate({"name": foreign.name}),
    )
    assert repeated.id == project.id


async def test_foreign_and_missing_projects_are_not_updatable(
    projects: ProjectManager, project: Project
) -> None:
    other = await a_user("other")
    for owner_id, project_id in ((other.id, project.id), (project.owner_id, uuid7())):
        with pytest.raises(FileNotFoundError, match="Project not found"):
            await projects.update(
                owner_id,
                project_id,
                type(project).Update.model_validate({"enabled": False}),
            )
    stored = await projects.get(project.owner_id, project_id=project.id)
    assert stored is not None
    assert stored.enabled


@pytest.mark.parametrize("name", ["", "   "])
def test_update_schema_rejects_blank_names(project: Project, name: str) -> None:
    with pytest.raises(ValidationError, match="name"):
        type(project).Update.model_validate({"name": name})


async def test_schema_rejects_storage_changes_and_null_required_fields(
    projects: ProjectManager, project: Project, tmp_path: Path
) -> None:
    for payload in (
        {"root": tmp_path / "other"},
        {"extra_roots": []},
        {"owner_id": uuid7()},
    ):
        with pytest.raises(ValidationError):
            type(project).Update.model_validate(payload)
    for field in ("name", "enabled"):
        with pytest.raises(ValidationError):
            await projects.update(
                project.owner_id,
                project.id,
                type(project).Update.model_validate({field: None}),
            )
    stored = await projects.get(project.owner_id, project_id=project.id)
    assert stored is not None
    assert stored.name == project.name
    assert stored.enabled
    assert project.root.is_dir()
