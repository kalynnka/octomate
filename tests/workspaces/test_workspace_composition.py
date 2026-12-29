from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, nullcontext
from dataclasses import field
from pathlib import Path

import anyio
import pytest
from anyio.lowlevel import checkpoint
from arcanus import Relation
from pydantic.dataclasses import dataclass
from uuid_utils.compat import uuid7

from octomate.schemas.project import Project
from octomate.schemas.volumes import Volume
from octomate.schemas.volumes.storage import HostDirectory
from octomate.schemas.workspaces import Workspace, WorkspaceVolumes
from tests.support.managers import a_project, a_workspace_manager


@dataclass
class RecordedDirectory(HostDirectory):
    events: list[str] = field(default_factory=list)

    @asynccontextmanager
    async def acquire(
        self, *, ephemeral: bool, existing_only: bool = False
    ) -> AsyncGenerator[Path]:
        async with super().acquire(
            ephemeral=ephemeral, existing_only=existing_only
        ) as path:
            self.events.append(f"enter {path.name}")
            try:
                yield path
            finally:
                self.events.append(f"exit {path.name}")


def test_workspace_requires_a_habitat(tmp_path: Path) -> None:
    storage = WorkspaceVolumes(
        thread_id=uuid7(), volume=Volume(storage=HostDirectory(tmp_path))
    )
    with pytest.raises(TypeError, match="requires a habitat"):
        Workspace(storage, None)  # type: ignore[ty:invalid-argument-type]


async def test_handoff_prepares_only_the_owned_project_volume(tmp_path: Path) -> None:
    manager = a_workspace_manager(root=tmp_path / "volumes")
    project = a_project(tmp_path / "project")
    foreign = Project(
        name="foreign",
        owner_id=uuid7(),
        volume_id=project.volume_id,
        volume=Relation(project.volume.value),
    )
    with pytest.raises(PermissionError, match="owners do not match"):
        await manager.prepare(foreign)
    assert not project.root.exists()
    assert await manager.prepare(project) == project.root
    assert project.root.is_dir()
    assert not manager.volumes.owner_root(project.owner_id).exists()


@pytest.mark.parametrize("fail", [False, True])
async def test_workspace_enters_all_volumes_and_unwinds_in_reverse_order(
    tmp_path: Path, fail: bool
) -> None:
    owner_id = uuid7()
    events: list[str] = []
    work = RecordedDirectory(tmp_path / "work")
    environments = RecordedDirectory(tmp_path / "environments")
    work.events = environments.events = events
    workspace = WorkspaceVolumes(
        thread_id=uuid7(),
        volume=Volume(owner_id=owner_id, storage=work, ephemeral=True),
        environments=Volume(
            owner_id=owner_id, storage=environments, usage="environments"
        ),
    )
    outcome = pytest.raises(RuntimeError, match="run failed") if fail else nullcontext()
    with outcome:
        async with workspace() as prepared:
            assert prepared is workspace
            assert prepared.path == work.path
            assert work.uses == environments.uses == 1
            (work.path / "temporary").touch()
            (environments.path / "package").touch()
            if fail:
                raise RuntimeError("run failed")
    assert events == [
        "enter work",
        "enter environments",
        "exit environments",
        "exit work",
    ]
    assert work.uses == environments.uses == 0
    assert not work.path.exists()
    assert (environments.path / "package").exists()


async def test_partial_preparation_releases_earlier_volumes(tmp_path: Path) -> None:
    owner_id = uuid7()
    work = HostDirectory(tmp_path / "work")
    broken = HostDirectory(tmp_path / "broken")
    broken.path.write_text("not a directory")
    workspace = WorkspaceVolumes(
        thread_id=uuid7(),
        volume=Volume(owner_id=owner_id, storage=work, ephemeral=True),
        environments=Volume(owner_id=owner_id, storage=broken),
    )
    with pytest.raises(FileExistsError):
        async with workspace():
            pytest.fail("A partially prepared workspace must not be yielded")
    assert work.uses == broken.uses == 0
    assert not work.path.exists()


async def test_cancellation_releases_all_volumes(tmp_path: Path) -> None:
    owner_id = uuid7()
    work = HostDirectory(tmp_path / "work")
    environments = HostDirectory(tmp_path / "environments")
    workspace = WorkspaceVolumes(
        thread_id=uuid7(),
        volume=Volume(owner_id=owner_id, storage=work, ephemeral=True),
        environments=Volume(owner_id=owner_id, storage=environments),
    )
    with anyio.CancelScope() as scope:
        async with workspace():
            (environments.path / "package").touch()
            scope.cancel()
            await checkpoint()
    assert work.uses == environments.uses == 0
    assert not work.path.exists()
    assert (environments.path / "package").exists()


def test_workspace_rejects_different_volume_owners(tmp_path: Path) -> None:
    work = HostDirectory(tmp_path / "work")
    other = HostDirectory(tmp_path / "other")
    with pytest.raises(ValueError, match="owners do not match"):
        WorkspaceVolumes(
            thread_id=uuid7(),
            volume=Volume(owner_id=uuid7(), storage=work),
            environments=Volume(owner_id=uuid7(), storage=other),
        )
