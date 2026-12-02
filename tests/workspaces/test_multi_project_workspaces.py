"""Each selected project keeps its own tree and snapshot within one workspace."""

import asyncio
import json
from contextlib import AsyncExitStack, nullcontext
from pathlib import Path

import anyio
import pytest
from anyio.lowlevel import checkpoint
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate.config.habitat import NativeHabitatConfig
from octomate.config.mirrors import GitIdentity
from octomate.database import async_session
from octomate.managers.habitat import HabitatManager
from octomate.managers.thread import ThreadManager
from octomate.managers.user import UserManager
from octomate.managers.workspaces import WorkspaceManager
from octomate.nerve import Nerve
from octomate.schemas.conversation import Conversation
from octomate.schemas.project import Project
from octomate.schemas.thread import Thread, ThreadKey
from octomate.schemas.volumes import GitVolume, UnregisteredProjectError, Volume
from octomate.schemas.volumes.git import run_git
from tests.support.managers import (
    PROJECT_OWNER_ID,
    a_project,
    a_registry,
    a_workspace_manager,
)
from tests.support.users import a_user


@pytest.fixture
async def composition(
    in_memory_engine: AsyncEngine, tmp_path: Path
) -> tuple[WorkspaceManager, Thread, list[Project]]:
    projects = [a_project(tmp_path / name) for name in ("primary", "additional")]
    for project in projects:
        project.root.mkdir()
        (project.root / f"{project.name}.txt").write_text(project.name)
    manager = a_workspace_manager(projects=await a_registry(*projects), root=tmp_path)
    thread = await ThreadManager(users=UserManager(), nerve=Nerve()).ensure(
        ThreadKey(channel_tentacle_id="test", chat_type="thread", chat_id="projects"),
        project=projects[0],
        additional_projects=projects[1:],
        owner_id=PROJECT_OWNER_ID,
    )
    return manager, thread, projects


async def test_resolution_preserves_each_tree_and_shares_owner_volumes_once(
    composition: tuple[WorkspaceManager, Thread, list[Project]],
) -> None:
    manager, thread, projects = composition
    workspace = await manager.resolve(
        thread.id,
        projects[0],
        PROJECT_OWNER_ID,
        "feature",
        additional_projects=projects[1:],
    )
    assert workspace.path == workspace.project_trees[0].path
    assert [tree.project_id for tree in workspace.project_trees] == [
        p.id for p in projects
    ]
    assert [tree.base_ref for tree in workspace.project_trees] == [
        "feature",
        None,
    ]
    assert len({tree.mirror_id for tree in workspace.project_trees}) == 2
    assert [volume.usage for volume in workspace.volumes] == [
        "tree",
        "tree",
        "cache",
        "home",
    ]
    assert all(not volume.path.exists() for volume in workspace.volumes)

    reopened = await manager.resolve(
        thread.id, projects[0], PROJECT_OWNER_ID, additional_projects=projects[1:]
    )
    assert [v.id for v in reopened.volumes] == [v.id for v in workspace.volumes]
    assert all(
        a.storage is b.storage
        for a, b in zip(workspace.volumes, reopened.volumes, strict=True)
    )
    async with async_session() as session:
        assert await session.count(Volume) == 8


@pytest.mark.parametrize("ending", ["normal", "failed", "explicit_save"])
async def test_each_tree_is_checkpointed_and_reopened_independently(
    composition: tuple[WorkspaceManager, Thread, list[Project]], ending: str
) -> None:
    manager, thread, projects = composition
    workspace = await manager.resolve(
        thread.id, projects[0], PROJECT_OWNER_ID, additional_projects=projects[1:]
    )
    if ending == "explicit_save":
        assert await manager.prepare(workspace) == workspace.path
    run = (
        manager.open(
            thread.id, projects[0], PROJECT_OWNER_ID, additional_projects=projects[1:]
        )
        if ending != "explicit_save"
        else nullcontext(workspace)
    )
    outcome = (
        pytest.raises(RuntimeError, match="run failed")
        if ending == "failed"
        else nullcontext()
    )
    with outcome:
        async with run as entered:
            assert entered.path == workspace.path
            for project, tree in zip(
                entered.projects, entered.project_trees, strict=True
            ):
                assert (tree.path / f"{project.name}.txt").read_text() == project.name
                assert (tree.path / ".git").is_dir()
                await run_git("checkout", "-b", f"work/{project.name}", cwd=tree.path)
                (tree.path / "work.txt").write_text(project.name)
            if ending == "failed":
                raise RuntimeError("run failed")
    if ending == "explicit_save":
        await manager.save(thread, PROJECT_OWNER_ID)

    for project, tree in zip(workspace.projects, workspace.project_trees, strict=True):
        mirror = await manager.mirrors.resolve(project)
        assert (
            await run_git("show", f"{tree.snapshot_ref}:work.txt", cwd=mirror.path)
            == project.name
        )
        assert tree.storage.uses == 0
        assert await manager.reclaim(tree)
        assert not tree.path.exists()

    reopened = await manager.resolve(
        thread.id, projects[0], PROJECT_OWNER_ID, additional_projects=projects[1:]
    )
    assert await manager.prepare(reopened) == workspace.path
    for project, tree, previous in zip(
        reopened.projects, reopened.project_trees, workspace.project_trees, strict=True
    ):
        assert tree.path == previous.path
        assert (tree.path / "work.txt").read_text() == project.name
        assert (
            await run_git("branch", "--show-current", cwd=tree.path)
        ).strip() == f"work/{project.name}"
        assert (
            await run_git("status", "--porcelain", cwd=tree.path)
        ).strip() == "?? work.txt"


async def test_preparation_includes_additional_trees_when_the_primary_already_exists(
    composition: tuple[WorkspaceManager, Thread, list[Project]],
) -> None:
    manager, thread, projects = composition
    primary = await manager.resolve(thread.id, projects[0], PROJECT_OWNER_ID)
    await manager.prepare(primary)
    (primary.path / "keep.txt").write_text("existing work")
    workspace = await manager.resolve(
        thread.id, projects[0], PROJECT_OWNER_ID, additional_projects=projects[1:]
    )
    assert not workspace.additional_checkouts[0].path.exists()
    await manager.prepare(workspace)
    assert (workspace.path / "keep.txt").read_text() == "existing work"
    assert (
        workspace.additional_checkouts[0].path / "additional.txt"
    ).read_text() == "additional"


async def test_partial_preparation_unwinds_all_entered_trees(
    composition: tuple[WorkspaceManager, Thread, list[Project]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, thread, projects = composition
    workspace = await manager.resolve(
        thread.id, projects[0], PROJECT_OWNER_ID, additional_projects=projects[1:]
    )
    materialize = GitVolume.materialize

    async def fail_additional(volume: GitVolume, mirror: GitVolume) -> Path:
        if volume.project_id == projects[1].id:
            assert workspace.volume.storage.uses == 1
            raise RuntimeError("additional tree failed")
        return await materialize(volume, mirror)

    monkeypatch.setattr(GitVolume, "materialize", fail_additional)
    with pytest.raises(RuntimeError, match="additional tree failed"):
        async with manager.enter(workspace):
            pytest.fail("A partially prepared workspace must not be yielded")
    assert all(volume.storage.uses == 0 for volume in workspace.volumes)
    assert workspace.path.is_dir()
    assert not workspace.additional_checkouts[0].path.exists()


async def test_cancellation_preserves_both_trees_and_releases_their_claims(
    composition: tuple[WorkspaceManager, Thread, list[Project]],
) -> None:
    manager, thread, projects = composition
    workspace = await manager.resolve(
        thread.id, projects[0], PROJECT_OWNER_ID, additional_projects=projects[1:]
    )
    with anyio.CancelScope() as scope:
        async with manager.enter(workspace):
            for project, tree in zip(
                workspace.projects, workspace.project_trees, strict=True
            ):
                (tree.path / "work.txt").write_text(project.name)
            scope.cancel()
            await checkpoint()
    for project, tree in zip(workspace.projects, workspace.project_trees, strict=True):
        assert (tree.path / "work.txt").read_text() == project.name
        assert not await manager.saved(tree)
    assert all(volume.storage.uses == 0 for volume in workspace.volumes)


@pytest.mark.parametrize(
    "invalid", ["foreign", "duplicate", "no_primary", "unregistered"]
)
async def test_invalid_selection_is_refused_before_registering_volumes(
    composition: tuple[WorkspaceManager, Thread, list[Project]], invalid: str
) -> None:
    manager, thread, projects = composition
    primary: Project | None = projects[0]
    additional = projects[1:]
    owner = PROJECT_OWNER_ID
    error = ValueError
    if invalid == "foreign":
        other = await a_user("other")
        additional = [
            a_project(projects[1].root.with_name("foreign"), owner_id=other.id)
        ]
        await a_registry(*additional)
        error = FileNotFoundError
    elif invalid == "duplicate":
        additional = projects
    elif invalid == "no_primary":
        primary = None
    else:
        owner = None
        error = UnregisteredProjectError
    async with async_session() as session:
        before = await session.count(Volume)
    with pytest.raises(error):
        await manager.resolve(thread.id, primary, owner, additional_projects=additional)
    async with async_session() as session:
        assert await session.count(Volume) == before


async def test_mirrors_are_resolved_concurrently(
    composition: tuple[WorkspaceManager, Thread, list[Project]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, thread, projects = composition
    barrier = asyncio.Barrier(len(projects))
    resolve = manager.mirrors.resolve

    async def concurrent_resolve(project: Project | None = None) -> GitVolume:
        await barrier.wait()
        return await resolve(project)

    monkeypatch.setattr(manager.mirrors, "resolve", concurrent_resolve)
    async with asyncio.timeout(10):
        workspace = await manager.resolve(
            thread.id, projects[0], PROJECT_OWNER_ID, additional_projects=projects[1:]
        )
    assert [tree.project_id for tree in workspace.project_trees] == [
        p.id for p in projects
    ]


@pytest.mark.parametrize("operation", ["enter", "prepare"])
async def test_mirrors_are_synced_concurrently(
    composition: tuple[WorkspaceManager, Thread, list[Project]],
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    manager, thread, projects = composition
    workspace = await manager.resolve(
        thread.id, projects[0], PROJECT_OWNER_ID, additional_projects=projects[1:]
    )
    barrier = asyncio.Barrier(len(projects))
    sync = manager.mirrors.sync

    async def concurrent_sync(project: Project) -> GitVolume:
        await barrier.wait()
        return await sync(project)

    monkeypatch.setattr(manager.mirrors, "sync", concurrent_sync)
    async with asyncio.timeout(10):
        if operation == "prepare":
            await manager.prepare(workspace)
        else:
            async with manager.enter(workspace):
                assert all(volume.storage.uses == 1 for volume in workspace.volumes)
    assert all(volume.storage.uses == 0 for volume in workspace.volumes)


@pytest.mark.parametrize("operation", ["prepare", "save"])
async def test_project_git_operations_are_concurrent(
    composition: tuple[WorkspaceManager, Thread, list[Project]],
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    manager, thread, projects = composition
    workspace = await manager.resolve(
        thread.id, projects[0], PROJECT_OWNER_ID, additional_projects=projects[1:]
    )
    barrier = asyncio.Barrier(len(projects))
    materialize = GitVolume.materialize
    save = GitVolume.checkpoint

    async def concurrent_materialize(volume: GitVolume, mirror: GitVolume) -> Path:
        await barrier.wait()
        return await materialize(volume, mirror)

    async def concurrent_save(
        volume: GitVolume, mirror: GitVolume, identity: GitIdentity
    ) -> None:
        await barrier.wait()
        await save(volume, mirror, identity)

    if operation == "prepare":
        monkeypatch.setattr(GitVolume, "materialize", concurrent_materialize)
        async with asyncio.timeout(10):
            await manager.prepare(workspace)
    else:
        await manager.prepare(workspace)
        monkeypatch.setattr(GitVolume, "checkpoint", concurrent_save)
        async with asyncio.timeout(10):
            await manager.save(thread, PROJECT_OWNER_ID)
        for tree in workspace.project_trees:
            assert await manager.saved(tree)


@pytest.mark.parametrize("operation", ["enter", "prepare"])
async def test_failed_sync_cancels_other_project_work(
    composition: tuple[WorkspaceManager, Thread, list[Project]],
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    manager, thread, projects = composition
    workspace = await manager.resolve(
        thread.id, projects[0], PROJECT_OWNER_ID, additional_projects=projects[1:]
    )
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def fail_sync(project: Project) -> GitVolume:
        if project.id == projects[0].id:
            await started.wait()
            raise RuntimeError("sync failed")
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        pytest.fail("The sibling sync must be cancelled")

    monkeypatch.setattr(manager.mirrors, "sync", fail_sync)
    async with asyncio.timeout(10), AsyncExitStack() as resources:
        pending = (
            manager.prepare(workspace)
            if operation == "prepare"
            else resources.enter_async_context(manager.enter(workspace))
        )
        with pytest.raises(ExceptionGroup) as raised:
            await pending
    assert len(raised.value.exceptions) == 1
    assert str(raised.value.exceptions[0]) == "sync failed"
    assert cancelled.is_set()
    assert all(volume.storage.uses == 0 for volume in workspace.volumes)


async def test_handoff_copies_every_tree_and_dismisses_them_independently(
    composition: tuple[WorkspaceManager, Thread, list[Project]],
) -> None:
    manager, source, projects = composition
    target = await ThreadManager(users=UserManager(), nerve=Nerve()).ensure(
        ThreadKey(
            channel_tentacle_id="test", chat_type="thread", chat_id="destination"
        ),
        project=projects[0],
        additional_projects=projects[1:],
        owner_id=PROJECT_OWNER_ID,
    )
    async with manager.open(
        source.id, projects[0], PROJECT_OWNER_ID, additional_projects=projects[1:]
    ) as original:
        for tree in original.project_trees:
            (tree.path / "new.txt").write_text(str(tree.project_id))
            (tree.path / ".gitignore").write_text(".env\n")
            (tree.path / ".env").write_text(f"ignored-{tree.project_id}")
    await manager.carry(source, target, PROJECT_OWNER_ID)
    async with manager.open(
        target.id, projects[0], PROJECT_OWNER_ID, additional_projects=projects[1:]
    ) as landing:
        for before, after in zip(
            original.project_trees, landing.project_trees, strict=True
        ):
            assert before.id != after.id
            assert before.path != after.path
            assert (after.path / "new.txt").read_text() == str(before.project_id)
            assert (after.path / ".env").read_text() == f"ignored-{before.project_id}"
            (after.path / "new.txt").write_text("destination work")
            assert (before.path / "new.txt").read_text() == str(before.project_id)
    assert await manager.dismiss(target, PROJECT_OWNER_ID)
    assert all(not tree.path.exists() for tree in landing.project_trees)
    assert all(tree.path.exists() for tree in original.project_trees)
    assert all(not (project.root / "new.txt").exists() for project in projects)


async def test_invocation_reopens_the_saved_selection(
    composition: tuple[WorkspaceManager, Thread, list[Project]],
) -> None:
    manager, thread, projects = composition
    habitat = HabitatManager(
        config=NativeHabitatConfig(), nerve=Nerve(), workspaces=manager
    )
    conversation = Conversation(thread_id=thread.id, agent_tentacle_id="test")
    async with habitat.invoke(
        thread=thread, conversation=conversation, owner_id=PROJECT_OWNER_ID
    ) as first:
        assert [project.id for project in first.workspace.projects] == [
            project.id for project in projects
        ]
        assert first.cwd == first.workspace.volume.path
        assert first.additional_dirs == [first.workspace.additional_checkouts[0].path]
        assert json.loads(first.project_context.split("\n", 1)[1]) == [
            {"name": project.name, "path": str(path)}
            for project, path in zip(
                projects, [first.cwd, *first.additional_dirs], strict=True
            )
        ]
        (first.workspace.additional_checkouts[0].path / "continued.txt").write_text(
            "first turn"
        )
    async with habitat.invoke(
        thread=thread, conversation=conversation, owner_id=PROJECT_OWNER_ID
    ) as resumed:
        assert resumed.additional_dirs == first.additional_dirs
        assert (
            resumed.workspace.additional_checkouts[0].path / "continued.txt"
        ).read_text() == "first turn"
