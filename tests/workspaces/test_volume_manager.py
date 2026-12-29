"""Volume identities and storage handles are shared without caching projects."""

import asyncio
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.config import AgentConfig
from octomate.database import async_session
from octomate.managers.project import ProjectManager
from octomate.managers.storages import HostStorageManager
from octomate.managers.volumes import VolumeManager
from octomate.schemas.volumes import Volume
from octomate.types.volumes import VolumeUsage
from tests.support.agents import FakeAgent
from tests.support.managers import a_thread
from tests.support.users import a_user


async def test_concurrent_chat_resolution_reuses_one_volume(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    owner = await a_user()
    thread = await a_thread()
    manager = VolumeManager(host_storage=HostStorageManager(tmp_path))
    async with asyncio.TaskGroup() as tasks:
        first = tasks.create_task(manager.tree(owner.id, thread))
        second = tasks.create_task(manager.tree(owner.id, thread))
    assert first.result().id == second.result().id
    assert first.result().storage is second.result().storage
    assert not first.result().path.exists()
    async with async_session() as session:
        assert await session.count(Volume) == 1


async def test_profile_lookup_is_read_only_and_scoped_to_owner_and_habitat(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    owner = await a_user()
    other = await a_user("other")
    manager = VolumeManager(host_storage=HostStorageManager(tmp_path))
    original = await manager.slot(owner.id, "srt")

    profile = await manager.get(owner.id, usage="srt")
    assert profile is not None
    assert profile.id == original.id
    assert profile.storage is original.storage
    assert profile.last_used_at == original.last_used_at
    assert await manager.get(other.id, usage="srt") is None
    assert await manager.get(owner.id, usage="native") is None
    with pytest.raises(ValueError, match="requires an ID, thread, or usage"):
        await manager.get(owner.id)
    with pytest.raises(ValueError, match="requires thread_id"):
        await manager.get(owner.id, usage="tree")
    async with async_session() as session:
        assert await session.count(Volume) == 1


@pytest.mark.parametrize("usage", ["native", "srt", "sbx", "environments", "tmp"])
async def test_shared_slots_survive_new_manager_instances(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
    usage: VolumeUsage,
) -> None:
    owner = await a_user()
    manager = VolumeManager(host_storage=HostStorageManager(tmp_path))
    volume = await manager.slot(owner.id, usage)
    async with volume() as path:
        (path / "history").write_text("retained")
    fresh = VolumeManager(host_storage=HostStorageManager(tmp_path))
    resumed = await fresh.slot(owner.id, usage)
    assert resumed.id == volume.id
    assert (resumed.path / "history").read_text() == "retained"


@pytest.mark.parametrize("usage", ["native", "srt", "sbx"])
async def test_home_retains_removed_agent_paths_across_restarts(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
    usage: VolumeUsage,
) -> None:
    owner = await a_user()
    other = await a_user("other")
    app = Octomate()
    app.volumes.host_storage.root = tmp_path
    async with app.http_client:
        app.connect(FakeAgent(octomate=app))
        first = FakeAgent(id="first", octomate=app)
        first.config = AgentConfig(type="first", protected_paths=(".first/token",))
        app.connect(first)
        home = await app.volumes.slot(owner.id, usage)
        assert home.protected_paths == [".first/token"]
        assert not (await app.volumes.slot(owner.id, "environments")).protected_paths

    restarted = Octomate()
    restarted.volumes.host_storage.root = tmp_path
    async with restarted.http_client:
        second = FakeAgent(id="second", octomate=restarted)
        second.config = AgentConfig(type="second", protected_paths=(".second/token",))
        restarted.connect(second)
        updated = await restarted.volumes.slot(owner.id, usage)
        assert updated.protected_paths == [".first/token", ".second/token"]
        other_home = await restarted.volumes.slot(other.id, usage)
        assert other_home.protected_paths == [".second/token"]

    fresh = VolumeManager(host_storage=HostStorageManager(tmp_path))
    resumed = await fresh.slot(owner.id, usage)
    assert resumed.id == home.id
    assert resumed.protected_paths == [".first/token", ".second/token"]


async def test_project_lookup_is_shared_read_only_and_owner_scoped(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    owner = await a_user("owner")
    other = await a_user("other")
    manager = VolumeManager(host_storage=HostStorageManager(tmp_path))
    project = await ProjectManager(volumes=manager).create(owner.id, name="shared")
    original = await project.volume
    volume = await manager.get(owner.id, original.id)
    assert volume is not None
    assert volume.storage is original.storage
    assert volume.last_used_at == original.last_used_at
    assert await manager.get(other.id, original.id) is None
    thread = await a_thread("chat")
    assert await manager.get(owner.id, thread_id=thread, usage="tree") is None
    chat = await manager.tree(owner.id, thread)
    loaded = await manager.get(owner.id, thread_id=thread, usage="tree")
    assert loaded is not None
    assert loaded.id == chat.id
    assert loaded.storage is chat.storage
    assert loaded.last_used_at == chat.last_used_at
    assert await manager.get(other.id, thread_id=thread, usage="tree") is None
    async with async_session() as session:
        assert await session.count(Volume) == 2
