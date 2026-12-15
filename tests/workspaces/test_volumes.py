"""Ordinary volumes persist storage descriptions independently of file contents."""

from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate.database import async_session
from octomate.schemas.volumes import Volume
from octomate.schemas.volumes.storage import HostDirectory
from tests.support.users import a_user


async def test_volume_round_trip_keeps_its_storage_identity(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    owner = await a_user()
    volume = Volume(owner_id=owner.id, storage=HostDirectory(tmp_path / "data"))
    async with async_session() as session:
        session.add(volume)
        await session.commit()
    async with async_session() as session:
        stored = await session.get(Volume, volume.id)
    assert stored is not None
    assert stored.storage.path == volume.path
    assert stored.owner_id == owner.id
    assert stored.protected_paths == []
    assert not stored.path.exists()


async def test_home_retains_protected_paths_across_sessions(
    in_memory_engine: AsyncEngine, tmp_path: Path
) -> None:
    owner = await a_user()
    home = Volume(owner_id=owner.id, usage="native", storage=HostDirectory(tmp_path))
    async with async_session() as session:
        session.add(home)
        await session.commit()
    async with async_session() as session:
        stored = await session.get(Volume, home.id)
        assert stored is not None
        assert stored.protected_paths == []
        stored.protected_paths = [".custom/token"]
        await session.commit()
    async with async_session() as session:
        reloaded = await session.get(Volume, home.id)
        assert reloaded is not None
        assert reloaded.protected_paths == [".custom/token"]


def test_home_rejects_protected_paths_outside_the_volume(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="relative to the agent home"):
        Volume(
            usage="native",
            storage=HostDirectory(tmp_path),
            protected_paths=["../token"],
        )


async def test_an_owner_has_only_one_home_volume(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    owner = await a_user()
    async with async_session() as session:
        session.add(
            Volume(
                owner_id=owner.id,
                usage="native",
                storage=HostDirectory(tmp_path / "first"),
            )
        )
        session.add(
            Volume(
                owner_id=owner.id,
                usage="native",
                storage=HostDirectory(tmp_path / "second"),
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()
