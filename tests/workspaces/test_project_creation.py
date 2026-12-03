"""Project creation publishes usable volumes and cleans up failed attempts."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from arcanus.materia.sqlalchemy import AsyncSession
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate.database import async_session
from octomate.managers.project import ProjectManager
from octomate.managers.storages import HostStorageManager
from octomate.managers.volumes import VolumeManager
from octomate.schemas.project import Project
from octomate.schemas.volumes import Volume
from tests.support.users import a_user


@pytest.fixture
def projects(in_memory_engine: AsyncEngine, tmp_path: Path) -> ProjectManager:
    return ProjectManager(
        volumes=VolumeManager(host_storage=HostStorageManager(tmp_path)),
    )


async def test_blank_project_is_persisted_with_a_usable_volume(
    projects: ProjectManager, tmp_path: Path
) -> None:
    owner = await a_user()
    project = await projects.create(
        owner.id, name=" scratch ", description="A blank project"
    )
    stored = await projects.get(owner.id, project_id=project.id)
    assert stored is not None
    assert type(stored) is Project
    assert stored.name == "scratch"
    assert stored.description == "A blank project"
    assert stored.root == tmp_path / "volumes" / str(owner.id) / "projects" / str(
        stored.id
    )
    volume = await projects.volumes.resolve(await stored.volume)
    assert type(volume) is Volume
    assert volume.id == stored.volume_id
    assert volume.owner_id == owner.id
    assert volume.path == stored.root
    assert not (volume.path / ".git").exists()
    async with volume() as path:
        (path / "notes.txt").write_text("keep across uses")
    async with volume() as path:
        assert (path / "notes.txt").read_text() == "keep across uses"


async def test_default_creation_and_archive_do_not_require_git(
    projects: ProjectManager,
) -> None:
    owner = await a_user()
    project = await projects.create(owner.id, name="notes")
    volume = await projects.volumes.resolve(await project.volume)
    async with volume() as path:
        (path / "notes.txt").write_text("keep this work")
    for enabled in (False, True):
        updated = await projects.update(
            owner.id,
            project.id,
            Project.Update.model_validate({"enabled": enabled}),
        )
        assert updated.enabled is enabled
        assert updated.volume_id == volume.id
        assert (volume.path / "notes.txt").read_text() == "keep this work"
        assert not (volume.path / ".git").exists()


async def test_same_named_projects_are_created_independently_for_each_owner(
    projects: ProjectManager,
) -> None:
    first_owner = await a_user("first")
    second_owner = await a_user("second")
    async with asyncio.TaskGroup() as tasks:
        first = tasks.create_task(projects.create(first_owner.id, name="same"))
        second = tasks.create_task(projects.create(second_owner.id, name="same"))
    assert first.result().root != second.result().root
    assert await projects.get(second_owner.id, project_id=first.result().id) is None


async def test_duplicate_name_is_rejected_before_creating_storage(
    projects: ProjectManager,
) -> None:
    owner = await a_user()
    project = await projects.create(owner.id, name="same")
    with pytest.raises(ValueError, match="already exists"):
        await projects.create(owner.id, name="same")
    assert list(project.root.parent.iterdir()) == [project.root]
    async with async_session() as session:
        assert await session.count(Project) == 1
        assert await session.count(Volume) == 1


@pytest.mark.parametrize("name", ["", "   "])
async def test_empty_name_is_rejected_without_storage(
    projects: ProjectManager, tmp_path: Path, name: str
) -> None:
    owner = await a_user()
    with pytest.raises(ValueError, match="must not be empty"):
        await projects.create(owner.id, name=name)
    assert not (tmp_path / "volumes").exists()


async def test_missing_owner_is_rejected_without_storage(
    projects: ProjectManager, tmp_path: Path
) -> None:
    with pytest.raises(FileNotFoundError, match="owner not found"):
        await projects.create(uuid7(), name="scratch")
    assert not (tmp_path / "volumes").exists()


@pytest.mark.parametrize("cancel", [False, True])
async def test_failed_creation_leaves_no_project_or_directory(
    projects: ProjectManager,
    tmp_path: Path,
    cancel: bool,
) -> None:
    owner = await a_user()
    error = asyncio.CancelledError() if cancel else RuntimeError("failed")
    with (
        patch.object(AsyncSession, "commit", new=AsyncMock(side_effect=error)),
        pytest.raises(type(error)),
    ):
        await projects.create(owner.id, name="scratch")
    directory = tmp_path / "volumes" / str(owner.id) / "projects"
    assert list(directory.iterdir()) == []
    async with async_session() as session:
        assert await session.count(Project) == 0
        assert await session.count(Volume) == 0
