"""Project creation publishes usable repositories and cleans up failed attempts."""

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
from octomate.managers.workspaces.mirrors import MirrorManager
from octomate.schemas.project import Project
from octomate.schemas.volumes import Volume
from octomate.schemas.volumes.git import GitCommandError, run_git
from tests.support.users import a_user


@pytest.fixture
def projects(in_memory_engine: AsyncEngine, tmp_path: Path) -> ProjectManager:
    return ProjectManager(
        volumes=VolumeManager(host_storage=HostStorageManager(tmp_path)),
    )


async def test_blank_project_is_persisted_with_a_usable_git_volume(
    projects: ProjectManager, tmp_path: Path
) -> None:
    owner = await a_user()
    project = await projects.create(
        owner.id, name=" scratch ", description="A blank repo"
    )
    stored = await projects.get(owner.id, project_id=project.id)
    assert stored is not None
    assert type(stored) is Project
    assert stored.name == "scratch"
    assert stored.description == "A blank repo"
    assert stored.root == tmp_path / "volumes" / str(owner.id) / "projects" / str(
        stored.id
    )
    volume = await projects.volumes.resolve(await stored.volume)
    assert volume.id == stored.volume_id
    assert volume.owner_id == owner.id
    assert volume.path == stored.root
    assert await run_git("symbolic-ref", "--short", "HEAD", cwd=volume.path) == "main\n"
    assert await run_git("rev-list", "--count", "HEAD", cwd=volume.path) == "1\n"
    assert await run_git("remote", cwd=volume.path) == ""
    assert await run_git("status", "--porcelain", cwd=volume.path) == ""
    mirror = await MirrorManager(volumes=projects.volumes).sync(stored)
    assert await run_git("rev-list", "--count", "HEAD", cwd=mirror.path) == "1\n"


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


async def test_github_creation_requires_the_ink_before_writing_files(
    projects: ProjectManager, tmp_path: Path
) -> None:
    owner = await a_user()
    unconfigured = ProjectManager(volumes=projects.volumes)
    with pytest.raises(ValueError, match="GitHub project creation is not configured"):
        await unconfigured.create(
            owner.id, name="repo", remote_url="https://github.com/example/repo"
        )
    assert not (tmp_path / "volumes").exists()
    async with async_session() as session:
        assert await session.count(Project) == 0
        assert await session.count(Volume) == 0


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


@pytest.mark.parametrize("failure", ["git", "database", "cancel"])
async def test_failed_creation_leaves_no_project_or_repository(
    projects: ProjectManager, tmp_path: Path, failure: str
) -> None:
    owner = await a_user()
    error = (
        asyncio.CancelledError() if failure == "cancel" else GitCommandError("failed")
    )
    target = (
        patch.object(AsyncSession, "commit", new=AsyncMock(side_effect=error))
        if failure == "database"
        else patch(
            "octomate.schemas.volumes.git.run_git", new=AsyncMock(side_effect=error)
        )
    )
    with target, pytest.raises(type(error)):
        await projects.create(owner.id, name="scratch")
    directory = tmp_path / "volumes" / str(owner.id) / "projects"
    assert list(directory.iterdir()) == []
    async with async_session() as session:
        assert await session.count(Project) == 0
        assert await session.count(Volume) == 0
