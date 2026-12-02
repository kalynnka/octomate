"""Thread bindings retain the concrete GitHub project variant."""

from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncEngine

from octomate.database import async_session
from octomate.managers.thread import ThreadManager
from octomate.managers.user import UserManager
from octomate.nerve import Nerve
from octomate.schemas.project import GithubProject
from octomate.schemas.thread import Thread, ThreadKey
from tests.support.managers import PROJECT_OWNER_ID, a_project, a_registry


async def test_github_thread_binding_round_trip(
    tmp_path: Path, in_memory_engine: AsyncEngine
) -> None:
    project = a_project(
        owner_id=PROJECT_OWNER_ID,
        root=tmp_path / "github",
        remote_url="https://github.com/example/repository.git",
    )
    await a_registry(project)
    thread = await ThreadManager(users=UserManager(), nerve=Nerve()).ensure(
        ThreadKey(
            channel_tentacle_id="test",
            chat_type="thread",
            chat_id="github",
            channel_thread_id="github-thread",
        ),
        project=project,
        owner_id=PROJECT_OWNER_ID,
    )
    async with async_session() as session:
        saved = await session.get(Thread, thread.id)
        assert saved is not None
        attributed = await saved.project
        assert isinstance(attributed, GithubProject)
        assert attributed.id == project.id
        assert attributed.remote_url == project.remote_url
