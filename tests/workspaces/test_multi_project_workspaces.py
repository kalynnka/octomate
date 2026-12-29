"""Selected projects mount their own volumes in selection order."""

from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from tests.support.managers import a_thread, a_workspace_manager
from tests.support.users import a_user


async def test_selected_projects_use_canonical_volumes_and_shared_owner_storage(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    owner = await a_user()
    manager = a_workspace_manager(root=tmp_path)
    first = await manager.projects.create(owner.id, name="first")
    second = await manager.projects.create(owner.id, name="second")
    async with manager.open(
        await a_thread(), first, owner.id, additional_projects=[second]
    ) as workspace:
        assert workspace.path == first.root
        assert [volume.id for volume in workspace.volumes[:2]] == [
            first.volume_id,
            second.volume_id,
        ]
        assert workspace.additional_volumes[0].path == second.root
        (workspace.path / "first.txt").touch()
        (workspace.additional_volumes[0].path / "second.txt").touch()
    assert (first.root / "first.txt").exists()
    assert (second.root / "second.txt").exists()


async def test_invalid_selection_fails_before_home_allocation(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    owner, other = await a_user(), await a_user("other")
    manager = a_workspace_manager(root=tmp_path)
    first = await manager.projects.create(owner.id, name="first")
    foreign = await manager.projects.create(other.id, name="foreign")
    with pytest.raises(ValueError, match="primary"):
        await manager.resolve(uuid7(), None, owner.id, additional_projects=[first])
    with pytest.raises(ValueError, match="duplicates"):
        await manager.resolve(uuid7(), first, owner.id, additional_projects=[first])
    with pytest.raises(FileNotFoundError):
        await manager.resolve(uuid7(), first, owner.id, additional_projects=[foreign])
    assert not manager.volumes.host_storage.slot(owner.id, "native").exists()
