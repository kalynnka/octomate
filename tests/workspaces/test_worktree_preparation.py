"""Worktrees use ordinary volumes and execute Git inside the selected habitat."""

import asyncio
import re
import shutil
from collections.abc import AsyncGenerator
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock

import pytest
from pydantic_ai.workspaces import CommandResult
from uuid_utils.compat import uuid7

from octomate.habitat import HabitatError, NativeHabitat
from octomate.managers.workspaces import WorkspaceManager
from octomate.schemas.volumes import Volume
from octomate.schemas.volumes.storage import HostDirectory
from tests.support.managers import a_workspace_manager


async def git(habitat: NativeHabitat, volume: Volume, *args: str) -> str:
    result = await habitat.run(
        ["git", *args],
        workdir=str(habitat.path(volume)),
        env={"HOME": str(habitat.mounts["home"])},
    )
    assert result.exit_code == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture
async def mounted(
    tmp_path: Path,
) -> AsyncGenerator[tuple[WorkspaceManager, NativeHabitat, Volume, Volume]]:
    owner = uuid7()
    source = Volume(owner_id=owner, storage=HostDirectory(tmp_path / "source"))
    destination = Volume(
        owner_id=owner, storage=HostDirectory(tmp_path / "sessions" / "checkout")
    )
    home = Volume(
        owner_id=owner, usage="home", storage=HostDirectory(tmp_path / "home")
    )
    habitat = NativeHabitat()
    async with source(), destination(), home():
        await habitat.prepare(source, destination, home)
        yield a_workspace_manager(root=tmp_path), habitat, source, destination


@pytest.fixture
async def repository(
    mounted: tuple[WorkspaceManager, NativeHabitat, Volume, Volume],
) -> tuple[WorkspaceManager, NativeHabitat, Volume, Volume]:
    _, habitat, source, _ = mounted
    await git(habitat, source, "init", "--initial-branch=main", "--template=")
    help_result = await habitat.run(
        ["git", "worktree", "add", "-h"], workdir=str(source.path)
    )
    if "relative-paths" not in help_result.stdout + help_result.stderr:
        pytest.skip("Git 2.48+ is required for relative worktree integration tests")
    (source.path / "tracked").write_text("committed\n")
    await git(habitat, source, "add", "tracked")
    await git(
        habitat,
        source,
        "-c",
        "user.name=Test User",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-m",
        "initial",
    )
    return mounted


async def test_worktree_reuses_dirty_files_and_leaves_source_unchanged(
    repository: tuple[WorkspaceManager, NativeHabitat, Volume, Volume],
) -> None:
    manager, habitat, source, destination = repository
    original = await git(habitat, source, "rev-parse", "HEAD")
    (source.path / "tracked").write_text("source changes\n")
    await manager.worktree(habitat, source, destination)
    assert (destination.path / "tracked").read_text() == "committed\n"
    assert await git(habitat, destination, "rev-parse", "HEAD") == original
    assert await git(habitat, destination, "branch", "--show-current") == ""
    await git(habitat, destination, "switch", "-c", "my-work")
    (destination.path / "tracked").write_text("unfinished changes\n")
    (destination.path / "untracked").write_text("keep")
    await manager.worktree(habitat, source, destination, ref="no-longer-needed")
    assert await git(habitat, destination, "branch", "--show-current") == "my-work"
    assert (destination.path / "tracked").read_text() == "unfinished changes\n"
    assert (destination.path / "untracked").read_text() == "keep"
    assert (source.path / "tracked").read_text() == "source changes\n"
    assert await git(habitat, source, "branch", "--show-current") == "main"
    assert await git(habitat, source, "rev-parse", "HEAD") == original


async def test_worktree_survives_a_different_mount_root(
    repository: tuple[WorkspaceManager, NativeHabitat, Volume, Volume],
    tmp_path: Path,
) -> None:
    manager, habitat, source, destination = repository
    await manager.worktree(habitat, source, destination)
    (destination.path / "untracked").write_text("keep")
    moved = tmp_path / "guest"
    moved.mkdir()
    # Keep the same volume hierarchy under a different habitat mount root.
    shutil.move(source.path, moved / "source")
    shutil.move(destination.path.parent, moved / "sessions")
    guest_source = source.model_copy(
        update={"storage": HostDirectory(moved / "source")}
    )
    guest_destination = destination.model_copy(
        update={"storage": HostDirectory(moved / "sessions" / "checkout")}
    )
    habitat.mounts["working"].clear()
    await habitat.prepare(guest_source, guest_destination)
    await manager.worktree(habitat, guest_source, guest_destination)
    assert (
        await git(habitat, guest_destination, "status", "--porcelain") == "?? untracked"
    )
    assert (guest_destination.path / "untracked").read_text() == "keep"
    listing = await git(habitat, guest_source, "worktree", "list", "--porcelain")
    assert f"worktree {guest_destination.path}" in listing
    assert "prunable" not in listing


@pytest.mark.parametrize("ref", ["missing-revision", "--orphan", "HEAD;touch injected"])
async def test_invalid_revision_does_not_create_a_checkout(
    repository: tuple[WorkspaceManager, NativeHabitat, Volume, Volume], ref: str
) -> None:
    manager, habitat, source, destination = repository
    with pytest.raises(HabitatError, match="Could not prepare Git worktree"):
        await manager.worktree(habitat, source, destination, ref=ref)
    assert not list(destination.path.iterdir())
    assert not (source.path / "injected").exists()


async def test_worktree_does_not_replace_existing_destination_files(
    repository: tuple[WorkspaceManager, NativeHabitat, Volume, Volume],
) -> None:
    manager, habitat, source, destination = repository
    (destination.path / "precious").write_text("keep")
    with pytest.raises(HabitatError):
        await manager.worktree(habitat, source, destination)
    assert (destination.path / "precious").read_text() == "keep"
    assert not (destination.path / ".git").exists()


async def test_unrelated_repository_is_not_reused(
    repository: tuple[WorkspaceManager, NativeHabitat, Volume, Volume],
) -> None:
    manager, habitat, source, destination = repository
    await git(habitat, destination, "init", "--template=")
    with pytest.raises(HabitatError, match="not a worktree"):
        await manager.worktree(habitat, source, destination)


@pytest.mark.parametrize("problem", ["blank", "subdirectory", "external-metadata"])
async def test_source_requires_its_own_mounted_repository(
    repository: tuple[WorkspaceManager, NativeHabitat, Volume, Volume], problem: str
) -> None:
    manager, habitat, source, destination = repository
    match problem:
        case "blank":
            shutil.rmtree(source.path / ".git")
        case "subdirectory":
            source = source.model_copy(
                update={"storage": HostDirectory(source.path / "child")}
            )
            source.path.mkdir()
            habitat.mounts["working"][source.id] = PurePosixPath(source.path)
        case "external-metadata":
            await git(
                habitat,
                source,
                "init",
                "--separate-git-dir",
                str(source.path.parent / "external-git"),
            )
    with pytest.raises(HabitatError):
        await manager.worktree(habitat, source, destination)
    assert not list(destination.path.iterdir())


async def test_worktree_starts_at_the_requested_revision(
    repository: tuple[WorkspaceManager, NativeHabitat, Volume, Volume],
) -> None:
    manager, habitat, source, destination = repository
    initial = await git(habitat, source, "rev-parse", "HEAD")
    await git(habitat, source, "tag", "start-here")
    (source.path / "tracked").write_text("next version\n")
    await git(
        habitat,
        source,
        "-c",
        "user.name=Test User",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-am",
        "next",
    )
    await manager.worktree(habitat, source, destination, ref="start-here")
    assert await git(habitat, destination, "rev-parse", "HEAD") == initial
    assert (destination.path / "tracked").read_text() == "committed\n"


async def test_older_git_is_rejected_before_touching_repository_contents(
    mounted: tuple[WorkspaceManager, NativeHabitat, Volume, Volume],
) -> None:
    manager, habitat, source, destination = mounted
    version = re.search(
        r"git version (\d+)\.(\d+)", await git(habitat, source, "version")
    )
    assert version is not None
    if tuple(map(int, version.groups())) >= (2, 48):
        pytest.skip("This check needs an installed Git older than 2.48")
    (source.path / "precious").write_text("keep")
    with pytest.raises(HabitatError, match=r"requires Git 2\.48"):
        await manager.worktree(habitat, source, destination)
    assert (source.path / "precious").read_text() == "keep"
    assert not (source.path / ".git").exists()
    assert not list(destination.path.iterdir())


async def test_concurrent_preparation_creates_one_checkout(
    repository: tuple[WorkspaceManager, NativeHabitat, Volume, Volume],
) -> None:
    manager, habitat, source, destination = repository
    async with asyncio.TaskGroup() as tasks:
        for _ in range(3):
            tasks.create_task(manager.worktree(habitat, source, destination))
    listing = await git(habitat, source, "worktree", "list", "--porcelain")
    assert listing.count(f"worktree {destination.path}\n") == 1


@pytest.mark.parametrize("problem", ["owner", "temporary", "unmounted", "same", "home"])
async def test_invalid_volume_composition_is_rejected_before_git(
    mounted: tuple[WorkspaceManager, NativeHabitat, Volume, Volume],
    monkeypatch: pytest.MonkeyPatch,
    problem: str,
) -> None:
    manager, habitat, source, destination = mounted
    match problem:
        case "owner":
            destination = destination.model_copy(update={"owner_id": uuid7()})
        case "temporary":
            destination.ephemeral = True
        case "unmounted":
            del habitat.mounts["working"][source.id]
        case "same":
            destination = source
        case "home":
            habitat.mounts["home"] = None
    run = AsyncMock(return_value=CommandResult(stdout="", stderr="", exit_code=0))
    monkeypatch.setattr(habitat, "run", run)
    with pytest.raises(ValueError, match=r"[Ww]orktree|Mount both"):
        await manager.worktree(habitat, source, destination)
    run.assert_not_called()


async def test_git_runs_with_guest_paths_and_the_mounted_owner_home(
    mounted: tuple[WorkspaceManager, NativeHabitat, Volume, Volume],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, habitat, source, destination = mounted
    habitat.mounts["working"] = {
        source.id: PurePosixPath("/volumes/source"),
        destination.id: PurePosixPath("/volumes/sessions/checkout"),
    }
    habitat.mounts["home"] = PurePosixPath("/volumes/home")
    run = AsyncMock(return_value=CommandResult(stdout="", stderr="", exit_code=0))
    monkeypatch.setattr(habitat, "run", run)
    await manager.worktree(habitat, source, destination, ref="release")
    call = run.call_args
    assert call is not None
    assert call.args[0][-3:] == [
        "/volumes/source",
        "/volumes/sessions/checkout",
        "release",
    ]
    assert call.kwargs == {
        "workdir": "/volumes/source",
        "env": {"HOME": "/volumes/home"},
    }
