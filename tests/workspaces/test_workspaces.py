"""Project files belong to persistent volumes, not session snapshots."""

import asyncio
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate.schemas.volumes import UnregisteredProjectError
from tests.support.managers import a_project, a_registry, a_thread, a_workspace_manager
from tests.support.users import a_user


async def test_project_sessions_share_the_volume_and_preserve_uncommitted_files(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    owner = await a_user()
    manager = a_workspace_manager(root=tmp_path)
    project = await manager.projects.create(owner.id, name="notes")
    first, second = await a_thread("first"), await a_thread("second")
    async with manager.open(first, project, owner.id) as workspace:
        assert workspace.volume.id == project.volume_id
        assert workspace.path == project.root
        (workspace.path / "notes.txt").write_text("uncommitted")
        async with manager.open(second, project, owner.id) as concurrent:
            assert concurrent.path == workspace.path
            assert concurrent.volume.storage is workspace.volume.storage
            assert concurrent.volume.storage.uses == 2
            assert (concurrent.path / "notes.txt").read_text() == "uncommitted"
    async with manager.open(second, project, owner.id) as resumed:
        assert (resumed.path / "notes.txt").read_text() == "uncommitted"
        assert not (resumed.path / ".git").exists()
    assert (project.root / "notes.txt").exists()


@pytest.mark.parametrize("cancel", [False, True])
async def test_project_failure_keeps_files_and_releases_storage(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
    cancel: bool,
) -> None:
    owner = await a_user()
    manager = a_workspace_manager(root=tmp_path)
    project = await manager.projects.create(owner.id, name="notes")
    error = asyncio.CancelledError() if cancel else RuntimeError("failed")
    workspace = await manager.resolve(await a_thread(), project, owner.id)
    # The error must originate inside the resource context to test its unwinding.
    with pytest.raises(type(error)):  # noqa: PT012
        async with workspace():
            (workspace.path / "notes.txt").write_text("saved by filesystem")
            raise error
    assert workspace.volume.storage.uses == 0
    assert (project.root / "notes.txt").read_text() == "saved by filesystem"


async def test_existing_repository_is_not_changed_by_workspace_entry(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    owner = await a_user()
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("repository configuration")
    (root / "ignored.env").write_text("keep")
    project = a_project(root, owner_id=owner.id)
    manager = a_workspace_manager(projects=await a_registry(project), root=tmp_path)
    async with manager.open(await a_thread(), project, owner.id):
        pass
    assert (root / ".git" / "config").read_text() == "repository configuration"
    assert (root / "ignored.env").read_text() == "keep"


async def test_projectless_threads_have_distinct_temporary_directories(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    owner = await a_user()
    manager = a_workspace_manager(root=tmp_path)
    async with manager.open(await a_thread("first"), None, owner.id) as first:
        async with manager.open(await a_thread("second"), None, owner.id) as second:
            assert first.path != second.path
            assert first.environments is not None
            assert second.environments is not None
            assert first.environments.id == second.environments.id
            (first.path / "scratch").touch()
            assert not (second.path / "scratch").exists()
            assert not (first.path / ".git").exists()
    assert not first.path.exists()
    assert not second.path.exists()
    assert first.home is not None
    assert first.home.path.exists()


async def test_foreign_and_anonymous_projects_fail_before_allocation(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    owner, other = await a_user(), await a_user("other")
    manager = a_workspace_manager(root=tmp_path)
    project = a_project(tmp_path / "private", owner_id=owner.id)
    with pytest.raises(FileNotFoundError):
        await manager.resolve(uuid7(), project, other.id)
    with pytest.raises(UnregisteredProjectError):
        await manager.resolve(uuid7(), project, None)
    assert not manager.volumes.host_storage.volumes_dir.exists()
