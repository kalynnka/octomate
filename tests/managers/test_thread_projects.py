"""Thread project selection is owned and atomic, with a fixed primary binding."""

import asyncio
from pathlib import Path
from typing import Literal

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate.database import async_session
from octomate.managers.files import FileManager
from octomate.managers.project import BindRefusal
from octomate.managers.thread import ThreadManager
from octomate.managers.user import UserManager
from octomate.nerve import Nerve
from octomate.schemas.project import Project
from octomate.schemas.thread import Thread, ThreadKey
from tests.support.managers import PROJECT_OWNER_ID, a_project, a_registry
from tests.support.users import a_user


@pytest.fixture
async def selection(
    in_memory_engine: AsyncEngine, tmp_path: Path
) -> tuple[ThreadManager, ThreadKey, list[Project]]:
    projects: list[Project] = [
        a_project(
            owner_id=PROJECT_OWNER_ID,
            root=tmp_path / "primary",
        ),
        a_project(tmp_path / "local"),
        a_project(
            owner_id=PROJECT_OWNER_ID,
            root=tmp_path / "github",
        ),
    ]
    registry = await a_registry(*projects)
    return (
        ThreadManager(
            files=FileManager(), projects=registry, users=UserManager(), nerve=Nerve()
        ),
        ThreadKey(channel_tentacle_id="test", chat_type="thread", chat_id="projects"),
        projects,
    )


@pytest.mark.parametrize("bind", [False, True])
async def test_selection_round_trips_through_thread_reads(
    selection: tuple[ThreadManager, ThreadKey, list[Project]], bind: bool
) -> None:
    manager, key, projects = selection
    if bind:
        thread = await manager.ensure(key, owner_id=PROJECT_OWNER_ID)
        thread = await manager.bind(
            thread.id, projects[0], additional_projects=list(reversed(projects[1:]))
        )
    else:
        thread = await manager.ensure(
            key,
            project=projects[0],
            additional_projects=list(reversed(projects[1:])),
            owner_id=PROJECT_OWNER_ID,
        )

    reads = [
        thread,
        await manager.get(thread.id),
        await manager.get(key, with_messages=False),
        await manager.ensure(key, project=projects[1], owner_id=PROJECT_OWNER_ID),
        await manager.ensure(key, additional_projects=[projects[0]]),
        *(await manager.list_threads()),
    ]
    for loaded in reads:
        assert loaded is not None
        assert loaded.project_id == projects[0].id
        assert isinstance(await loaded.project, Project)
        additional = await loaded.additional_projects
        assert [p.id for p in additional] == [p.id for p in projects[1:]]
        assert isinstance(additional[1], Project)

    with pytest.raises(BindRefusal, match="binds once"):
        await manager.bind(thread.id, projects[0], additional_projects=[projects[1]])
    reloaded = await manager.get(thread.id)
    assert reloaded is not None
    assert [p.id for p in await reloaded.additional_projects] == [
        p.id for p in projects[1:]
    ]


@pytest.mark.parametrize("replacement", [[], [1], [2], [2, 1]])
async def test_additional_projects_can_be_replaced_without_rebinding(
    selection: tuple[ThreadManager, ThreadKey, list[Project]],
    replacement: list[int],
) -> None:
    manager, key, projects = selection
    thread = await manager.ensure(
        key,
        project=projects[0],
        additional_projects=[projects[1]],
        owner_id=PROJECT_OWNER_ID,
    )
    updated = await manager.set_additional_projects(
        thread, [projects[index] for index in replacement]
    )
    stored = await manager.get(thread.id)
    assert stored is not None
    for read in (updated, stored):
        assert read.project_id == projects[0].id
        assert [item.id for item in await read.additional_projects] == sorted(
            projects[index].id for index in replacement
        )


@pytest.mark.parametrize("invalid", ["foreign", "disabled", "missing"])
async def test_replacing_additional_projects_validates_persisted_ownership(
    selection: tuple[ThreadManager, ThreadKey, list[Project]], invalid: str
) -> None:
    manager, key, projects = selection
    thread = await manager.ensure(
        key,
        project=projects[0],
        additional_projects=[projects[1]],
        owner_id=PROJECT_OWNER_ID,
    )
    if invalid == "foreign":
        other = await a_user("other")
        foreign = a_project(Path("foreign"), owner_id=other.id)
        await a_registry(foreign)
        projects[2] = foreign.model_copy(update={"owner_id": PROJECT_OWNER_ID})
    async with async_session() as session:
        project = await session.get(Project, projects[2].id)
        assert project is not None
        match invalid:
            case "disabled":
                project.enabled = False
            case "missing":
                await session.delete(project)
        await session.commit()
    with pytest.raises(FileNotFoundError, match="Project not found"):
        await manager.set_additional_projects(thread, [projects[2]])
    stored = await manager.get(thread.id)
    assert stored is not None
    assert stored.project_id == projects[0].id
    assert [item.id for item in await stored.additional_projects] == [projects[1].id]


@pytest.mark.parametrize("replacement", [[0], [1, 1]])
async def test_replacing_additional_projects_refuses_duplicates(
    selection: tuple[ThreadManager, ThreadKey, list[Project]],
    replacement: list[int],
) -> None:
    manager, key, projects = selection
    thread = await manager.ensure(key, project=projects[0], owner_id=PROJECT_OWNER_ID)
    with pytest.raises(ValueError, match="duplicates"):
        await manager.set_additional_projects(
            thread, [projects[index] for index in replacement]
        )
    stored = await manager.get(thread.id)
    assert stored is not None
    assert stored.project_id == projects[0].id
    assert not await stored.additional_projects


@pytest.mark.parametrize("bind", [False, True])
@pytest.mark.parametrize("index", [0, 2], ids=["primary", "additional"])
@pytest.mark.parametrize("invalid", ["foreign", "disabled", "missing"])
async def test_persisted_eligibility_is_checked_before_any_binding(
    selection: tuple[ThreadManager, ThreadKey, list[Project]],
    bind: bool,
    index: int,
    invalid: str,
) -> None:
    manager, key, projects = selection
    thread = await manager.ensure(key, owner_id=PROJECT_OWNER_ID) if bind else None
    if invalid == "foreign":
        other = await a_user("other")
        foreign = a_project(Path("foreign"), owner_id=other.id)
        await a_registry(foreign)
        projects[index] = foreign.model_copy(update={"owner_id": PROJECT_OWNER_ID})
    async with async_session() as session:
        stored = await session.get(Project, projects[index].id)
        assert stored is not None
        if invalid == "disabled":
            stored.enabled = False
        elif invalid == "missing":
            await session.delete(stored)
        await session.commit()

    # The caller still holds the formerly eligible project objects.
    operation = (
        manager.ensure(
            key,
            project=projects[0],
            additional_projects=projects[1:],
            owner_id=PROJECT_OWNER_ID,
        )
        if thread is None
        else manager.bind(thread.id, projects[0], additional_projects=projects[1:])
    )
    with pytest.raises(FileNotFoundError, match="Project not found"):
        await operation

    stored_thread = await manager.get(key)
    if thread is None:
        assert stored_thread is None
    else:
        assert stored_thread is not None
        assert stored_thread.project_id is None
        assert not await stored_thread.additional_projects


@pytest.mark.parametrize("bind", [False, True])
@pytest.mark.parametrize("duplicate", [0, 1], ids=["primary", "additional"])
async def test_duplicate_selection_is_refused(
    selection: tuple[ThreadManager, ThreadKey, list[Project]],
    bind: bool,
    duplicate: int,
) -> None:
    manager, key, projects = selection
    additional = [projects[1], projects[duplicate]]
    thread = await manager.ensure(key, owner_id=PROJECT_OWNER_ID) if bind else None
    operation = (
        manager.ensure(
            key,
            project=projects[0],
            additional_projects=additional,
            owner_id=PROJECT_OWNER_ID,
        )
        if thread is None
        else manager.bind(thread.id, projects[0], additional_projects=additional)
    )
    with pytest.raises(ValueError, match="duplicates"):
        await operation
    stored = await manager.get(key)
    assert stored is None or stored.project_id is None


@pytest.mark.parametrize("bind", [False, True])
async def test_project_selection_requires_a_registered_owner(
    selection: tuple[ThreadManager, ThreadKey, list[Project]], bind: bool
) -> None:
    manager, key, projects = selection
    thread = await manager.ensure(key) if bind else None
    operation = (
        manager.ensure(key, project=projects[0], additional_projects=projects[1:])
        if thread is None
        else manager.bind(thread.id, projects[0], additional_projects=projects[1:])
    )
    with pytest.raises(PermissionError, match="registered owner"):
        await operation


async def test_additional_projects_require_a_primary(
    selection: tuple[ThreadManager, ThreadKey, list[Project]],
) -> None:
    manager, key, projects = selection
    with pytest.raises(ValueError, match="require a primary"):
        await manager.ensure(
            key, additional_projects=projects, owner_id=PROJECT_OWNER_ID
        )
    assert await manager.get(key) is None


@pytest.mark.parametrize("bind", [False, True])
async def test_membership_write_failure_rolls_back_the_primary_binding(
    selection: tuple[ThreadManager, ThreadKey, list[Project]],
    in_memory_engine: AsyncEngine,
    bind: bool,
) -> None:
    manager, key, projects = selection
    thread = await manager.ensure(key, owner_id=PROJECT_OWNER_ID) if bind else None
    async with in_memory_engine.begin() as connection:
        await connection.exec_driver_sql(
            "CREATE TRIGGER refuse_membership BEFORE INSERT ON thread_additional_projects "
            "BEGIN SELECT RAISE(ABORT, 'membership failed'); END"
        )

    operation = (
        manager.ensure(
            key,
            project=projects[0],
            additional_projects=projects[1:],
            owner_id=PROJECT_OWNER_ID,
        )
        if thread is None
        else manager.bind(thread.id, projects[0], additional_projects=projects[1:])
    )
    with pytest.raises(IntegrityError, match="membership failed"):
        await operation
    stored = await manager.get(key)
    if thread is None:
        assert stored is None
    else:
        assert stored is not None
        assert stored.project_id is None
        assert not await stored.additional_projects


async def test_concurrent_bindings_cannot_combine_selections(
    selection: tuple[ThreadManager, ThreadKey, list[Project]],
) -> None:
    manager, key, projects = selection
    thread = await manager.ensure(key, owner_id=PROJECT_OWNER_ID)
    results = await asyncio.gather(
        manager.bind(thread.id, projects[0], additional_projects=[projects[1]]),
        manager.bind(thread.id, projects[1], additional_projects=[projects[2]]),
        return_exceptions=True,
    )
    bound = [result for result in results if isinstance(result, Thread)]
    assert len(bound) == 1
    assert sum(isinstance(result, BindRefusal) for result in results) == 1
    stored = await manager.get(thread.id)
    assert stored is not None
    expected = projects[1] if stored.project_id == projects[0].id else projects[2]
    assert [p.id for p in await stored.additional_projects] == [expected.id]


async def test_binding_reloads_after_waiting_for_the_thread_key_lock(
    selection: tuple[ThreadManager, ThreadKey, list[Project]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, key, projects = selection
    thread = await manager.ensure(key, owner_id=PROJECT_OWNER_ID)
    lock = manager.lock(key)
    acquire = lock.acquire
    waiting = asyncio.Event()

    async def acquire_and_signal() -> Literal[True]:
        waiting.set()
        return await acquire()

    async def bind() -> None:
        with pytest.raises(BindRefusal, match="binds once"):
            await manager.bind(
                thread.id, projects[1], additional_projects=[projects[2]]
            )

    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        async with lock:
            monkeypatch.setattr(lock, "acquire", acquire_and_signal)
            tasks.create_task(bind())
            await waiting.wait()
            async with async_session() as session:
                stored = await session.get(Thread, thread.id)
                assert stored is not None
                stored.project_id = projects[0].id
                await session.commit()

    stored = await manager.get(thread.id)
    assert stored is not None
    assert stored.project_id == projects[0].id
    assert not await stored.additional_projects
