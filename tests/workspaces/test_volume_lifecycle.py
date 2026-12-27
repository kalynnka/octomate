"""Logical volumes own content lifecycle over their recorded host storage."""

import json
from contextlib import AsyncExitStack
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock

import anyio
import pytest
from anyio.lowlevel import checkpoint
from pydantic_ai.workspaces import CommandResult
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate.database import async_session
from octomate.habitat import NativeHabitat
from octomate.schemas.volumes import Volume
from octomate.schemas.volumes.storage import HostDirectory
from octomate.types.volumes import VolumeUsage
from tests.support.users import a_user


@pytest.mark.parametrize(
    "usage", ["environments", "attachments", "native", "srt", "sbx"]
)
async def test_loaded_volume_prepares_and_retains_its_storage(
    in_memory_engine: AsyncEngine, tmp_path: Path, usage: VolumeUsage
) -> None:
    owner = await a_user()
    storage = HostDirectory(tmp_path / usage)
    volume = Volume(owner_id=owner.id, usage=usage, storage=storage)
    async with async_session() as session:
        session.add(volume)
        await session.commit()
    async with async_session() as session:
        loaded = await session.one_or_none(
            Volume, expressions=[Volume["id"] == volume.id]
        )
    assert loaded is not None
    storage = loaded.storage
    assert not storage.path.exists()

    async with loaded() as path:
        assert path.is_dir()
        assert list(path.iterdir()) == []
        assert storage.uses == 1
        (path / "package.whl").write_text("cached")
        async with async_session() as session:
            session.add(loaded)
            await session.commit()
        async with in_memory_engine.connect() as connection:
            payload = await connection.scalar(text("SELECT storage FROM volumes"))
        assert json.loads(payload) == {"kind": "host-directory", "path": str(path)}

    assert storage.uses == 0
    assert (storage.path / "package.whl").read_text() == "cached"


async def test_mounting_open_volumes_preserves_existing_state(
    tmp_path: Path,
) -> None:
    owner_id = uuid7()
    home = Volume(
        owner_id=owner_id, usage="native", storage=HostDirectory(tmp_path / "home")
    )
    environments = Volume(
        owner_id=owner_id,
        usage="environments",
        storage=HostDirectory(tmp_path / "environments"),
    )
    habitat = NativeHabitat(mode="native")
    async with home():
        await habitat.prepare(home)
        transcript = home.path / "session.jsonl"
        transcript.write_text("retained history")

    async with home(), environments():
        await habitat.prepare(home, environments)

        assert environments.path.is_dir()
        assert transcript.read_text() == "retained history"


async def test_volume_entry_reports_a_blocked_root(tmp_path: Path) -> None:
    obstruction = tmp_path / "home"
    obstruction.write_text("keep")
    volume = Volume(
        owner_id=uuid7(), usage="native", storage=HostDirectory(obstruction)
    )

    with pytest.raises(FileExistsError):
        async with volume():
            pytest.fail("A blocked volume was opened")

    assert obstruction.read_text() == "keep"


async def test_mount_preparation_uses_only_the_habitat_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    volume = Volume(
        owner_id=uuid7(),
        usage="environments",
        storage=HostDirectory(tmp_path / "unmounted"),
    )
    habitat = NativeHabitat(mode="native")
    monkeypatch.setattr(
        habitat, "path", lambda volume: PurePosixPath("/guest/environments")
    )
    run = AsyncMock(
        return_value=CommandResult(
            stdout="/guest/environments\n", stderr="", exit_code=0
        )
    )
    monkeypatch.setattr(habitat, "run", run)

    await habitat.prepare(volume)

    run.assert_awaited_once()
    command = run.await_args_list[0].args[0]
    assert command[4:] == [
        "/guest/environments",
        "/guest/.mounts",
        f"/guest/.mounts/{volume.id}",
    ]
    assert all(
        call.kwargs["workdir"] == "/guest/environments" for call in run.await_args_list
    )
    assert habitat.mounts["environments"] == PurePosixPath("/guest/environments")
    assert habitat.environment["OCTOMATE_ENVIRONMENTS_DIR"] == "/guest/environments"
    assert not volume.path.exists()


async def test_overlapping_temporary_uses_release_only_after_the_last_exit(
    tmp_path: Path,
) -> None:
    storage = HostDirectory(tmp_path / "scratch")
    volume = Volume(owner_id=uuid7(), ephemeral=True, storage=storage)
    reloaded = Volume.model_validate(volume.model_dump())
    reloaded.storage = storage
    # The later use ends after the earlier one; these lifetimes are not nested.
    async with AsyncExitStack() as later:
        async with volume() as path:
            (path / "work").write_text("in use")
            await later.enter_async_context(reloaded())
            assert storage.uses == 2
        assert storage.uses == 1
        assert (path / "work").read_text() == "in use"
    assert storage.uses == 0
    assert not storage.path.exists()


@pytest.mark.parametrize("ephemeral", [False, True])
async def test_cancelled_directory_use_balances_claim_and_respects_retention(
    tmp_path: Path, ephemeral: bool
) -> None:
    storage = HostDirectory(tmp_path / "directory")
    volume = Volume(owner_id=uuid7(), ephemeral=ephemeral, storage=storage)
    with anyio.CancelScope() as scope:
        async with volume() as path:
            (path / "work").write_text("unfinished")
            scope.cancel()
            await checkpoint()
    assert storage.uses == 0
    assert storage.path.exists() is not ephemeral


@pytest.mark.parametrize("path", ["../peer", "/volumes/../peer"])
def test_storage_rejects_parent_traversal(path: str) -> None:
    with pytest.raises(ValueError, match="parent traversal"):
        HostDirectory(Path(path))
