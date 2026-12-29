"""Session worktrees are prepared centrally within the selected project volumes."""

import asyncio
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.database import async_session
from octomate.habitat import NativeHabitat
from octomate.managers.invocation import Invocation
from octomate.schemas.conversation import Conversation
from octomate.schemas.project import Project
from octomate.schemas.thread import Thread, ThreadKey
from octomate.schemas.user import HabitatPreferences
from octomate.schemas.volumes import Volume
from tests.support.agents import FakeAgent
from tests.support.users import a_user
from tests.workspaces.test_worktree_preparation import git


@pytest.fixture
async def project_session(
    in_memory_engine: AsyncEngine,
) -> tuple[Octomate, Thread, list[Project]]:
    app = Octomate()
    owner = await a_user()
    projects = [
        await app.projects.create(owner.id, name=name)
        for name in ("primary", "additional")
    ]
    home = await app.volumes.slot(owner.id, "native")
    habitat = NativeHabitat(mode="native")
    async with home():
        await habitat.prepare(home)
        for project in projects:
            volume = await project.volume
            await habitat.prepare(volume)
            await git(
                habitat,
                habitat.path(volume),
                "init",
                "--initial-branch=main",
                "--template=",
            )
            help_result = await habitat.run(
                ["git", "worktree", "add", "-h"], workdir=str(volume.path)
            )
            if "relative-paths" not in help_result.stdout + help_result.stderr:
                pytest.skip("Git 2.48+ is required for session worktrees")
            (volume.path / "tracked").write_text(project.name)
            await git(habitat, habitat.path(volume), "add", "tracked")
            await git(
                habitat,
                habitat.path(volume),
                "-c",
                "user.name=Test User",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-m",
                "initial",
            )
    thread = await app.threads.ensure(
        ThreadKey(channel_tentacle_id="test", chat_type="thread", chat_id="worktree"),
        project=projects[0],
        additional_projects=projects[1:],
        owner_id=owner.id,
        worktree=True,
    )
    return app, thread, projects


async def test_continuation_reopens_the_same_checkouts_after_manager_restart(
    project_session: tuple[Octomate, Thread, list[Project]],
) -> None:
    app, thread, projects = project_session
    conversation = Conversation(thread_id=thread.id, agent_tentacle_id="test")
    async with app.invocations.invoke(
        FakeAgent(id=conversation.agent_tentacle_id, octomate=app),
        preferences={"habitat": HabitatPreferences(name="native", mode="native")},
        owner_id=thread.owner_id,
        thread=thread,
        conversation=conversation,
    ) as invocation:
        workspace = invocation.workspace
        volumes = [workspace.storage.volume, *workspace.storage.additional_volumes]
        checkouts = [invocation.cwd, *invocation.additional_dirs]
        assert [volume.id for volume in volumes] == [
            project.volume_id for project in projects
        ]
        assert set(invocation.habitat.mounts["working"]) == {
            volume.id for volume in volumes
        }
        assert len(invocation.additional_dirs) == 1
        assert str(invocation.cwd) in invocation.project_context
        for project, checkout in zip(projects, checkouts, strict=True):
            path = Path(checkout)
            assert path == project.root / ".worktrees" / str(thread.id)
            assert (path / "tracked").read_text() == project.name
            (path / "tracked").write_text("unfinished")
            (path / "untracked").write_text("keep")
            assert (
                await git(invocation.habitat, checkout, "branch", "--show-current")
                == ""
            )

    restarted = Octomate()
    loaded = await restarted.threads.get(thread.id, with_messages=False)
    assert loaded is not None
    assert loaded.worktree
    async with restarted.invocations.invoke(
        FakeAgent(id=conversation.agent_tentacle_id, octomate=restarted),
        preferences={"habitat": HabitatPreferences(name="native", mode="native")},
        owner_id=thread.owner_id,
        thread=loaded,
        conversation=conversation,
    ) as continued:
        assert [
            volume.id
            for volume in (
                continued.volume,
                *continued.workspace.storage.additional_volumes,
            )
        ] == [project.volume_id for project in projects]
        assert continued.cwd == invocation.cwd
        assert continued.additional_dirs == invocation.additional_dirs
        for project, checkout in zip(projects, checkouts, strict=True):
            assert (Path(checkout) / "tracked").read_text() == "unfinished"
            assert (Path(checkout) / "untracked").read_text() == "keep"
            assert (project.root / "tracked").read_text() == project.name


async def test_different_threads_get_independent_worktrees(
    project_session: tuple[Octomate, Thread, list[Project]],
) -> None:
    app, thread, projects = project_session
    other = await app.threads.ensure(
        thread.key.model_copy(update={"chat_id": "other"}),
        project=projects[0],
        owner_id=thread.owner_id,
        worktree=True,
    )

    async def invoke(selected: Thread) -> Invocation:
        async with app.invocations.invoke(
            FakeAgent(id="test", octomate=app),
            preferences={"habitat": HabitatPreferences(name="native", mode="native")},
            owner_id=selected.owner_id,
            thread=selected,
            conversation=Conversation(thread_id=selected.id, agent_tentacle_id="test"),
        ) as invocation:
            return invocation

    async with asyncio.TaskGroup() as group:
        invocations = [
            group.create_task(invoke(selected)) for selected in (thread, other)
        ]
    first, second = [task.result() for task in invocations]
    assert first.volume.id == second.volume.id == projects[0].volume_id
    assert first.cwd != second.cwd
    (Path(first.cwd) / "tracked").write_text("first only")
    assert (Path(second.cwd) / "tracked").read_text() == projects[0].name
    assert (projects[0].root / "tracked").read_text() == projects[0].name
    async with async_session() as session:
        volumes = await session.list(Volume)
    assert len(volumes) == len(projects) + 4
    assert {volume.usage for volume in volumes} == {
        None,
        "native",
        "environments",
        "attachments",
        "tmp",
    }
    assert all(volume.thread_id is None for volume in volumes)


async def test_blank_repository_fails_before_an_invocation_is_yielded(
    project_session: tuple[Octomate, Thread, list[Project]],
) -> None:
    app, thread, projects = project_session
    blank = await app.projects.create(projects[0].owner_id, name="blank")
    thread = await app.threads.ensure(
        thread.key.model_copy(update={"chat_id": "blank"}),
        project=blank,
        owner_id=thread.owner_id,
        worktree=True,
    )
    with pytest.raises(ExceptionGroup, match="TaskGroup"):
        async with app.invocations.invoke(
            FakeAgent(id="test", octomate=app),
            preferences={"habitat": HabitatPreferences(name="native", mode="native")},
            owner_id=thread.owner_id,
            thread=thread,
            conversation=Conversation(thread_id=thread.id, agent_tentacle_id="test"),
        ):
            pytest.fail("An invalid repository must fail before the agent starts")
    assert not (blank.root / ".git").exists()


@pytest.mark.parametrize("worktree", [False, True])
async def test_worktree_selection_is_fixed_and_omission_preserves_it(
    in_memory_engine: AsyncEngine,
    worktree: bool,
) -> None:
    app = Octomate()
    owner = await a_user()
    project = await app.projects.create(owner.id, name="project")
    key = ThreadKey(channel_tentacle_id="test", chat_type="thread", chat_id="choice")
    thread = await app.threads.ensure(
        key, project=project, owner_id=owner.id, worktree=worktree
    )
    assert thread.worktree is worktree
    assert (await app.threads.ensure(key)).worktree is worktree
    with pytest.raises(ValueError, match="cannot be changed"):
        await app.threads.ensure(key, worktree=not worktree)


async def test_projectless_worktree_choice_does_not_create_a_thread(
    in_memory_engine: AsyncEngine,
) -> None:
    app = Octomate()
    owner = await a_user()
    key = ThreadKey(channel_tentacle_id="test", chat_type="thread", chat_id="invalid")
    with pytest.raises(ValueError, match="requires a driven project"):
        await app.threads.ensure(key, owner_id=owner.id, worktree=True)
    assert await app.threads.get(key) is None
