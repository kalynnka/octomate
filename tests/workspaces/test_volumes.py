"""Ordinary volumes persist storage descriptions independently of file contents."""

from pathlib import Path, PurePosixPath

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate.database import async_session
from octomate.schemas.volumes import Volume, VolumeMount
from octomate.schemas.volumes.storage import HostDirectory
from octomate.types.volumes import VolumeUsage
from tests.support.users import a_user


@pytest.mark.parametrize("directory", [".", ".worktrees/thread", "thread"])
def test_mount_round_trip_across_roots(tmp_path: Path, directory: str) -> None:
    volume = Volume(storage=HostDirectory(tmp_path / "unmounted"))
    base = PurePosixPath(directory)
    first = VolumeMount(volume=volume, root=PurePosixPath("/workspace"), directory=base)
    second = VolumeMount(
        volume=volume, root=PurePosixPath("/other") / base, directory=base
    )
    path = first.relative(PurePosixPath("/workspace/reports/result.pdf"))
    assert path == base / "reports/result.pdf"
    assert second.resolve(path) == PurePosixPath("/other") / path
    assert second.relative(second.resolve(path)) == path
    assert first.resolve(base) == first.root
    assert first.relative(first.root) == base
    assert not volume.path.exists()


@pytest.mark.parametrize(
    ("root", "directory"),
    [
        ("relative", "."),
        ("/work", "/absolute"),
        ("/work/..", "."),
        ("/work", "../other"),
    ],
)
def test_mount_requires_valid_roots(tmp_path: Path, root: str, directory: str) -> None:
    volume = Volume(storage=HostDirectory(tmp_path))
    with pytest.raises(ValueError, match="mount"):
        VolumeMount(
            volume=volume, root=PurePosixPath(root), directory=PurePosixPath(directory)
        )


def test_mount_rejects_paths_outside_either_root(tmp_path: Path) -> None:
    mount = VolumeMount(
        volume=Volume(storage=HostDirectory(tmp_path)),
        root=PurePosixPath("/work"),
        directory=PurePosixPath("thread"),
    )
    for path in ("work/file", "/worker/file", "/work/../file", "/work/invalid\0"):
        with pytest.raises(PermissionError):
            mount.relative(PurePosixPath(path))
    for path in ("/thread/file", "thread2/file", "thread/../file", "thread/invalid\0"):
        with pytest.raises(PermissionError):
            mount.resolve(PurePosixPath(path))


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


@pytest.mark.parametrize("usage", ["native", "tmp"])
async def test_an_owner_has_only_one_volume_per_slot(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
    usage: VolumeUsage,
) -> None:
    owner = await a_user()
    async with async_session() as session:
        session.add(
            Volume(
                owner_id=owner.id,
                usage=usage,
                storage=HostDirectory(tmp_path / "first"),
            )
        )
        session.add(
            Volume(
                owner_id=owner.id,
                usage=usage,
                storage=HostDirectory(tmp_path / "second"),
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()
