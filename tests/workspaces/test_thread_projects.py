"""Additional workspace projects retain independent persisted identities."""

from pathlib import Path

import pytest
from arcanus.materia.sqlalchemy import selectinload
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate.database import async_session
from octomate.managers.thread import ThreadManager
from octomate.managers.user import UserManager
from octomate.nerve import Nerve
from octomate.schemas.project import GithubProject, Project
from octomate.schemas.thread import Thread, ThreadKey
from tests.support.managers import PROJECT_OWNER_ID, a_project, a_registry


@pytest.fixture(params=["local", "github"])
async def project_thread(
    tmp_path: Path, in_memory_engine: AsyncEngine, request: pytest.FixtureRequest
) -> tuple[Thread, list[Project]]:
    projects: list[Project] = [
        a_project(tmp_path / "primary"),
        a_project(tmp_path / "local"),
        GithubProject(
            owner_id=PROJECT_OWNER_ID,
            root=tmp_path / "github",
            remote_url="https://github.com/example/repository.git",
        ),
    ]
    if request.param == "github":
        projects[0] = GithubProject(
            owner_id=PROJECT_OWNER_ID,
            root=tmp_path / "primary",
            remote_url="https://github.com/example/primary.git",
        )
    await a_registry(*projects)
    thread = await ThreadManager(users=UserManager(), nerve=Nerve()).ensure(
        ThreadKey(
            channel_tentacle_id="test",
            chat_type="thread",
            chat_id="workspace",
            channel_thread_id="workspace-thread",
        ),
        project=projects[0],
        owner_id=PROJECT_OWNER_ID,
    )
    return thread, projects


async def test_additional_projects_round_trip_without_replacing_the_primary(
    project_thread: tuple[Thread, list[Project]],
) -> None:
    thread, projects = project_thread
    async with async_session() as session:
        saved = await session.get(
            Thread, thread.id, options=[selectinload(Thread["additional_projects"])]
        )
        assert saved is not None
        additional = await saved.additional_projects
        assert not additional
        additional.extend(projects[1:])
        await session.commit()
    async with async_session() as session:
        saved = await session.get(
            Thread, thread.id, options=[selectinload(Thread["additional_projects"])]
        )
        assert saved is not None
        assert saved.project_id == projects[0].id
        primary = await saved.project
        assert primary is not None
        assert primary.id == projects[0].id
        assert type(primary) is type(projects[0])
        additional = await saved.additional_projects
        assert [project.id for project in additional] == [p.id for p in projects[1:]]
        assert isinstance(additional[1], GithubProject)
        assert "additional_projects" not in saved.model_dump()


async def test_duplicate_project_membership_rolls_back(
    project_thread: tuple[Thread, list[Project]],
) -> None:
    thread, projects = project_thread
    async with async_session() as session:
        saved = await session.get(
            Thread, thread.id, options=[selectinload(Thread["additional_projects"])]
        )
        assert saved is not None
        additional = await saved.additional_projects
        additional.extend([projects[1], projects[1]])
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()
    async with async_session() as session:
        saved = await session.get(
            Thread, thread.id, options=[selectinload(Thread["additional_projects"])]
        )
        assert saved is not None
        assert not await saved.additional_projects


@pytest.mark.parametrize("deleted", ["thread", "project"])
async def test_deleting_a_member_removes_links_without_deleting_other_projects(
    project_thread: tuple[Thread, list[Project]], deleted: str
) -> None:
    thread, projects = project_thread
    async with async_session() as session:
        saved = await session.get(
            Thread, thread.id, options=[selectinload(Thread["additional_projects"])]
        )
        assert saved is not None
        additional = await saved.additional_projects
        additional.extend(projects[1:])
        await session.commit()
    async with async_session() as session:
        target = (
            await session.get(Thread, thread.id)
            if deleted == "thread"
            else await session.get(Project, projects[1].id)
        )
        assert target is not None
        await session.delete(target)
        await session.commit()
    async with async_session() as session:
        assert await session.get(Project, projects[0].id) is not None
        assert await session.get(Project, projects[2].id) is not None
        if deleted == "thread":
            assert await session.get(Thread, thread.id) is None
            return
        saved = await session.get(
            Thread, thread.id, options=[selectinload(Thread["additional_projects"])]
        )
        assert saved is not None
        assert saved.project_id == projects[0].id
        assert [p.id for p in await saved.additional_projects] == [projects[2].id]
