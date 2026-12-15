"""An active temporary volume can become a persistent named project in place."""

import asyncio
from contextlib import nullcontext
from pathlib import Path
from typing import Literal
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate.database import AsyncSession, async_session
from octomate.managers.files import FileManager
from octomate.managers.thread import ThreadManager
from octomate.managers.user import UserManager
from octomate.managers.workspaces import WorkspaceManager
from octomate.nerve import Nerve
from octomate.schemas.project import Project
from octomate.schemas.thread import ThreadKey
from octomate.schemas.volumes import Volume
from tests.support.managers import a_thread, a_workspace_manager
from tests.support.users import a_user


@pytest.fixture
async def workspaces(in_memory_engine: AsyncEngine, tmp_path: Path) -> WorkspaceManager:
    return a_workspace_manager(root=tmp_path)


@pytest.mark.parametrize("outcome", ["normal", "failure", "cancel"])
async def test_promotion_preserves_the_active_directory_and_resumes_after_restart(
    workspaces: WorkspaceManager,
    tmp_path: Path,
    outcome: Literal["normal", "failure", "cancel"],
) -> None:
    owner = await a_user()
    threads = ThreadManager(
        files=FileManager(),
        projects=workspaces.projects,
        nerve=Nerve(),
        users=UserManager(),
    )
    thread = await threads.ensure(
        ThreadKey(channel_tentacle_id="test", chat_type="thread", chat_id="task"),
        owner_id=owner.id,
    )
    error = asyncio.CancelledError() if outcome == "cancel" else RuntimeError("failed")
    expected = nullcontext() if outcome == "normal" else pytest.raises(type(error))
    workspace = await workspaces.resolve(thread.id, None, owner.id)
    path = workspace.path
    project: Project | None = None
    with expected:
        async with workspace():
            (path / "notes.txt").write_text("unfinished work")
            (path / ".git").mkdir()
            (path / ".git" / "config").write_text("existing git configuration")
            project = await workspaces.projects.promote(
                owner.id,
                workspace.volume.id,
                name=" promoted ",
                description="Work worth keeping",
            )
            assert project.name == "promoted"
            assert project.root == path
            assert project.volume_id == workspace.volume.id
            assert not project.volume.value.ephemeral
            assert workspace.volume.storage.retained
            if outcome != "normal":
                raise error
    assert project is not None
    assert workspace.volume.storage.uses == 0
    fresh = a_workspace_manager(root=tmp_path)
    stored = await fresh.projects.get(owner.id, project_id=project.id)
    assert stored is not None
    assert stored.root == path
    assert stored.description == "Work worth keeping"
    async with fresh.open(thread.id, None, owner.id) as resumed:
        assert resumed.path == path
        assert resumed.volume.id == project.volume_id
        assert (path / "notes.txt").read_text() == "unfinished work"
    bound = await threads.bind(thread.id, stored)
    assert bound.project_id == stored.id
    async with fresh.open(thread.id, stored, owner.id) as selected:
        assert selected.path == path
        assert (path / ".git" / "config").read_text() == "existing git configuration"


async def test_promotion_protects_overlapping_older_temporary_uses(
    workspaces: WorkspaceManager,
) -> None:
    owner = await a_user()
    thread_id = await a_thread()
    async with workspaces.open(thread_id, None, owner.id) as first:
        (first.path / "notes").write_text("keep")
        async with workspaces.open(thread_id, None, owner.id) as second:
            assert first.volume is not second.volume
            assert first.volume.storage is second.volume.storage
            assert first.volume.storage.uses == 2
            await workspaces.projects.promote(owner.id, second.volume.id, name="kept")
        assert first.volume.storage.uses == 1
    assert (first.path / "notes").read_text() == "keep"


@pytest.mark.parametrize("name", ["", "   ", "taken"])
async def test_invalid_project_leaves_temporary_cleanup_unchanged(
    workspaces: WorkspaceManager, name: str
) -> None:
    owner = await a_user()
    await workspaces.projects.create(owner.id, name="taken")
    async with workspaces.open(await a_thread(), None, owner.id) as workspace:
        (workspace.path / "notes").write_text("temporary")
        with pytest.raises(IntegrityError if name == "taken" else ValidationError):
            await workspaces.projects.promote(owner.id, workspace.volume.id, name=name)
        assert not workspace.volume.storage.retained
        assert (workspace.path / "notes").exists()
        async with async_session() as session:
            volume = await session.get(Volume, workspace.volume.id)
            assert volume is not None
            assert volume.ephemeral
            assert await session.count(Project) == 1
    assert not workspace.path.exists()


@pytest.mark.parametrize("cancel", [False, True])
async def test_failed_commit_does_not_retain_or_publish_the_volume(
    workspaces: WorkspaceManager, cancel: bool
) -> None:
    owner = await a_user()
    async with workspaces.open(await a_thread(), None, owner.id) as workspace:
        error = asyncio.CancelledError() if cancel else RuntimeError("commit failed")
        with (
            patch.object(AsyncSession, "commit", new=AsyncMock(side_effect=error)),
            pytest.raises(type(error)),
        ):
            await workspaces.projects.promote(
                owner.id, workspace.volume.id, name="not published"
            )
        assert not workspace.volume.storage.retained
        async with async_session() as session:
            volume = await session.get(Volume, workspace.volume.id)
            assert volume is not None
            assert volume.ephemeral
            assert await session.count(Project) == 0
    assert not workspace.path.exists()


async def test_promotion_refuses_foreign_missing_inactive_and_persistent_volumes(
    workspaces: WorkspaceManager,
) -> None:
    owner, other = await a_user(), await a_user("other")
    with pytest.raises(FileNotFoundError, match="Volume not found"):
        await workspaces.projects.promote(owner.id, uuid7(), name="missing")
    async with workspaces.open(await a_thread(), None, owner.id) as workspace:
        with pytest.raises(FileNotFoundError, match="Volume not found"):
            await workspaces.projects.promote(other.id, workspace.volume.id, name="no")
        assert not workspace.volume.storage.retained
    with pytest.raises(ValueError, match="active workspace"):
        await workspaces.projects.promote(owner.id, workspace.volume.id, name="gone")
    home = await workspaces.volumes.slot(owner.id, "native")
    with pytest.raises(ValueError, match="temporary working volume"):
        await workspaces.projects.promote(owner.id, home.id, name="home")
    existing = await workspaces.projects.create(owner.id, name="existing")
    with pytest.raises(ValueError, match="temporary working volume"):
        await workspaces.projects.promote(owner.id, existing.volume_id, name="again")


async def test_concurrent_promotions_publish_only_one_project(
    workspaces: WorkspaceManager,
) -> None:
    owner = await a_user()
    async with workspaces.open(await a_thread(), None, owner.id) as workspace:

        async def promote(name: str) -> Project | ValueError:
            try:
                return await workspaces.projects.promote(
                    owner.id, workspace.volume.id, name=name
                )
            except ValueError as error:
                return error

        async with asyncio.TaskGroup() as tasks:
            first = tasks.create_task(promote("first"))
            second = tasks.create_task(promote("second"))
        results = [first.result(), second.result()]
        assert sum(isinstance(item, Project) for item in results) == 1
        assert sum(isinstance(item, ValueError) for item in results) == 1
        async with async_session() as session:
            assert await session.count(Project) == 1
    assert workspace.path.exists()
