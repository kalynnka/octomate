"""Volume registration persists locations without creating their contents."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import anyio
import pytest
from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate.database import async_session
from octomate.managers.storages import HostStorageManager
from octomate.managers.volumes import VolumeManager
from octomate.managers.workspaces.mirrors import MirrorManager
from octomate.schemas.project import Project
from octomate.schemas.volumes import GitVolume, Volume
from octomate.schemas.volumes.git import run_git
from octomate.schemas.volumes.storage import HostDirectory
from octomate.types.volumes import VolumeUsage
from tests.support.managers import a_project, a_registry, a_thread, a_workspace_manager
from tests.support.users import a_user


async def test_missing_lookup_creates_neither_rows_nor_directories(
    in_memory_engine: AsyncEngine, tmp_path: Path
) -> None:
    owner = await a_user()
    thread_id = await a_thread()
    volumes = VolumeManager(host_storage=HostStorageManager())
    paths_before = {path async for path in anyio.Path(tmp_path).iterdir()}

    assert await volumes.find(owner.id, thread_id, None) is None

    async with async_session() as session:
        assert await session.count(Volume) == 0
    assert {path async for path in anyio.Path(tmp_path).iterdir()} == paths_before


@pytest.mark.parametrize("github", [False, True])
async def test_project_owns_canonical_volume_independent_of_thread_volumes(
    in_memory_engine: AsyncEngine, tmp_path: Path, github: bool
) -> None:
    owner = await a_user()
    project = a_project(
        tmp_path / "project",
        owner_id=owner.id,
        remote_url="https://github.com/example/project.git" if github else None,
    )
    await a_registry(project)
    volumes = VolumeManager(host_storage=HostStorageManager(root=tmp_path))
    mirror = await volumes.mirror(project.id, tmp_path / "mirror")
    first_thread, second_thread = await a_thread("first"), await a_thread("second")
    first = await volumes.tree(owner.id, first_thread, project.id, mirror=mirror)
    second = await volumes.tree(owner.id, second_thread, project.id, mirror=mirror)
    async with async_session() as session:
        loaded = await session.get(Project, project.id)
    assert loaded is not None
    assert type(loaded) is type(project)
    canonical = await loaded.volume
    assert isinstance(canonical, GitVolume)
    assert canonical.id == loaded.volume_id == project.volume_id
    assert canonical.owner_id == owner.id
    assert canonical.path == project.root
    assert canonical.thread_id is None
    assert canonical.project_id is None
    assert len({canonical.id, mirror.id, first.id, second.id}) == 4
    assert len({canonical.path, mirror.path, first.path, second.path}) == 4
    assert "volume" not in loaded.model_dump()


async def test_lookup_does_not_touch_activity_but_acquisition_does(
    in_memory_engine: AsyncEngine, tmp_path: Path
) -> None:
    owner = await a_user()
    before = datetime(2025, 1, 1, tzinfo=UTC)
    original = GitVolume(
        storage=HostDirectory(Path("storage") / str(uuid7())),
        owner_id=owner.id,
        usage="tree",
        thread_id=await a_thread(),
        base_ref="refs/tags/start",
        ephemeral=True,
        last_used_at=before,
    )
    async with async_session() as session:
        session.add(original)
        await session.commit()
    volumes = VolumeManager(host_storage=HostStorageManager())
    paths_before = {path async for path in anyio.Path(tmp_path).iterdir()}
    assert original.thread_id is not None

    found = await volumes.find(owner.id, original.thread_id, None)
    assert found is not None
    assert found.last_used_at == before
    reused = await volumes.tree(owner.id, original.thread_id, None, "other")

    assert reused.id == original.id
    assert reused.base_ref == original.base_ref
    assert reused.created_at == original.created_at
    reloaded = await volumes.find(owner.id, original.thread_id, None)
    assert reloaded is not None
    assert reloaded.last_used_at > before
    assert {path async for path in anyio.Path(tmp_path).iterdir()} == paths_before


async def test_shared_registry_serializes_allocation_across_workspace_managers(
    in_memory_engine: AsyncEngine, tmp_path: Path
) -> None:
    owner = await a_user()
    thread_id = await a_thread()
    volumes = VolumeManager(host_storage=HostStorageManager(root=tmp_path))
    first = a_workspace_manager(volumes=volumes)
    second = a_workspace_manager(volumes=volumes)

    resolved = await asyncio.gather(
        first.resolve(thread_id, None, owner.id),
        second.resolve(thread_id, None, owner.id),
    )

    assert resolved[0].volume is not None
    assert resolved[1].volume is not None
    assert resolved[0].volume.id == resolved[1].volume.id
    assert resolved[0].path == resolved[1].path
    assert not resolved[0].path.exists()
    first_cache = resolved[0].cache
    second_cache = resolved[1].cache
    assert first_cache is not None
    assert second_cache is not None
    assert first_cache.id == second_cache.id
    # The tree, the owner's cache and configuration, and the blank mirror the
    # tree forks from.
    async with async_session() as session:
        assert await session.count(Volume) == 4
    assert first.volumes is second.volumes is volumes


async def test_reloaded_volumes_share_active_storage_lifetime(
    in_memory_engine: AsyncEngine,
) -> None:
    owner = await a_user()
    thread_id = await a_thread()
    volumes = VolumeManager(host_storage=HostStorageManager())
    mirror = await MirrorManager(volumes=volumes).create()
    first = await volumes.tree(owner.id, thread_id, None, mirror=mirror)

    async with first() as path:
        (path / "work").write_text("retained")
        second = await volumes.find(owner.id, thread_id, None)
        assert second is not None
        assert second.storage is first.storage
        assert second.storage.uses == 1
        async with second():
            assert first.storage.uses == 2
            assert (path / "work").read_text() == "retained"
        assert first.storage.uses == 1
    assert first.storage.uses == 0
    assert not path.exists()


async def test_recorded_storage_moves_with_the_root(
    in_memory_engine: AsyncEngine, tmp_path: Path
) -> None:
    owner = await a_user()
    volumes = VolumeManager(host_storage=HostStorageManager(root=tmp_path / "first"))
    original = await volumes.tree(owner.id, await a_thread(), None)
    assert original.thread_id is not None
    beneath = original.path.relative_to(tmp_path / "first")
    recorded = TypeAdapter(HostDirectory).dump_python(original.storage, mode="json")
    assert recorded == {"kind": "host-directory", "path": str(beneath)}

    moved = VolumeManager(host_storage=HostStorageManager(root=tmp_path / "second"))
    reloaded = await moved.find(owner.id, original.thread_id, None)

    assert reloaded is not None
    assert reloaded.path == tmp_path / "second" / beneath
    assert not reloaded.path.exists()


@pytest.mark.parametrize("usage", ["cache", "home"])
async def test_an_owner_keeps_one_volume_of_a_kind_apart_from_other_owners(
    in_memory_engine: AsyncEngine, tmp_path: Path, usage: VolumeUsage
) -> None:
    alice, bob = await a_user("alice"), await a_user("bob")
    volumes = VolumeManager(host_storage=HostStorageManager(root=tmp_path))

    first, again = await asyncio.gather(
        volumes.slot(alice.id, usage), volumes.slot(alice.id, usage)
    )
    other = await volumes.slot(bob.id, usage)
    reloaded = await VolumeManager(host_storage=HostStorageManager(root=tmp_path)).slot(
        alice.id, usage
    )

    assert first.id == again.id == reloaded.id != other.id
    assert first.storage is again.storage
    assert first.path == tmp_path / "volumes" / str(alice.id) / usage
    assert reloaded.path == first.path
    assert other.path == tmp_path / "volumes" / str(bob.id) / usage
    assert not first.ephemeral
    assert not first.path.exists()
    async with async_session() as session:
        assert await session.count(Volume) == 2


@pytest.mark.parametrize(
    "directory", [".claude/memory", ".codex/memories", ".codex/memories_v2"]
)
async def test_harness_memory_survives_chat_cleanup_and_manager_recreation(
    in_memory_engine: AsyncEngine, tmp_path: Path, directory: str
) -> None:
    alice, bob = await a_user("alice"), await a_user("bob")
    first = a_workspace_manager(root=tmp_path)
    thread_id = await a_thread()

    async with first.open(thread_id, None, alice.id) as workspace:
        home = workspace.home
        assert home is not None
        assert all(volume.usage != "memory" for volume in workspace.volumes)
        memory = home.path / directory
        memory.mkdir(parents=True)
        (memory / "MEMORY.md").write_text("Alice's notes")

    assert not workspace.path.exists()
    assert home.storage.uses == 0
    second = a_workspace_manager(root=tmp_path)
    async with second.open(await a_thread("later"), None, alice.id) as resumed:
        kept = resumed.home
        assert kept is not None
        assert kept.id == home.id
        assert kept.path == home.path
        assert (kept.path / directory / "MEMORY.md").read_text() == "Alice's notes"

    async with second.open(thread_id, None, bob.id) as peer:
        other = peer.home
        assert other is not None
        assert other.id != home.id
        assert other.path != home.path
        assert list(other.path.iterdir()) == []

    async with second.open(await a_thread("visitor"), None, None) as anonymous:
        assert all(volume.usage != "memory" for volume in anonymous.volumes)


async def test_scopes_and_retention_queries_preserve_volume_identity(
    in_memory_engine: AsyncEngine, tmp_path: Path
) -> None:
    alice, bob = await a_user("alice"), await a_user("bob")
    thread_id = await a_thread()
    project = a_project(tmp_path / "project")
    await a_registry(project)
    volumes = VolumeManager(host_storage=HostStorageManager())
    paths_before = {path async for path in anyio.Path(tmp_path).iterdir()}

    project_tree = await volumes.tree(alice.id, thread_id, project.id)
    chat_tree = await volumes.tree(alice.id, thread_id, None)
    peer_tree = await volumes.tree(bob.id, thread_id, None)
    directory = Volume(
        storage=HostDirectory(Path("storage") / str(uuid7())),
        owner_id=alice.id,
        usage="cache",
    )
    async with async_session() as session:
        session.add(directory)
        await session.commit()

    assert len({project_tree.id, chat_tree.id, peer_tree.id}) == 3
    assert not project_tree.ephemeral
    assert chat_tree.ephemeral
    assert peer_tree.ephemeral
    assert [volume.id for volume in await volumes.project_trees()] == [project_tree.id]
    assert await volumes.owned([project_tree.id, directory.id, uuid7()]) == {
        project_tree.id,
        directory.id,
    }
    assert {path async for path in anyio.Path(tmp_path).iterdir()} == paths_before


async def test_mirror_identity_and_location_survive_registry_recreation(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    first = VolumeManager(host_storage=HostStorageManager())
    mirror, concurrent = await asyncio.gather(
        first.mirror(None, tmp_path / "original"),
        first.mirror(None, tmp_path / "original"),
    )
    reloaded = await VolumeManager(host_storage=HostStorageManager()).mirror(
        None, tmp_path / "changed"
    )
    assert mirror.id == concurrent.id == reloaded.id
    assert reloaded.owner_id is None
    assert reloaded.usage == "mirror"
    assert not reloaded.ephemeral
    assert reloaded.storage.path == tmp_path / "original"
    assert not reloaded.path.exists()
    async with async_session() as session:
        assert await session.count(Volume) == 1


async def test_existing_named_mirror_keeps_its_checkpoint_after_rename(
    in_memory_engine: AsyncEngine, tmp_path: Path
) -> None:
    project = a_project(tmp_path / "source", name="original")
    project.root.mkdir()
    (project.root / "readme.md").write_text("source")
    projects = await a_registry(project)
    volumes = VolumeManager(host_storage=HostStorageManager(root=tmp_path))
    legacy_path = tmp_path / "mirrors" / project.name
    original = await volumes.mirror(project.id, legacy_path)
    await MirrorManager(volumes=volumes).sync(project)
    checkpoint = f"refs/octomate/trees/{uuid7()}"
    await run_git("update-ref", checkpoint, "HEAD", cwd=legacy_path)
    head = await run_git("rev-parse", checkpoint, cwd=legacy_path)

    async with async_session() as session:
        stored = await session.get(Project, project.id)
        assert stored is not None
        stored.name = "renamed"
        await session.commit()
    reloaded = await projects.get(project.owner_id, project_id=project.id)
    assert reloaded is not None
    fresh = MirrorManager(
        volumes=VolumeManager(host_storage=HostStorageManager(root=tmp_path))
    )
    mirror = await fresh.sync(reloaded)

    assert mirror.id == original.id
    assert mirror.path == legacy_path
    assert await run_git("rev-parse", checkpoint, cwd=mirror.path) == head
    assert not fresh.path(reloaded).exists()


async def test_tree_reloads_its_service_mirror_without_an_attachment(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    owner = await a_user()
    volumes = VolumeManager(host_storage=HostStorageManager())
    mirror = await volumes.mirror(None, tmp_path / "mirror")
    tree = await volumes.tree(owner.id, await a_thread(), None, mirror=mirror)
    assert tree.thread_id is not None
    loaded = await VolumeManager(host_storage=HostStorageManager()).find(
        owner.id, tree.thread_id, None
    )
    assert loaded is not None
    source = await loaded.mirror
    assert source is not None
    assert loaded.mirror_id == source.id == mirror.id
    assert source.storage.path == mirror.storage.path
    assert source.owner_id is None
    assert not source.storage.path.exists()
    assert not loaded.storage.path.exists()
