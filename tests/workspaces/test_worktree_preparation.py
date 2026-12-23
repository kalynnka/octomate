"""Worktrees use ordinary volumes and execute Git inside the selected habitat."""

import asyncio
import re
import shutil
from collections.abc import AsyncGenerator
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock

import pytest
from pydantic import UUID7
from pydantic_ai.workspaces import CommandResult
from uuid_utils.compat import uuid7

from octomate.habitat import HabitatError, NativeHabitat
from octomate.habitat.base import Habitat
from octomate.managers.workspaces import WorkspaceManager
from octomate.schemas.volumes import Volume
from octomate.schemas.volumes.storage import HostDirectory
from tests.support.managers import a_workspace_manager


async def git(habitat: Habitat, directory: Path | PurePosixPath, *args: str) -> str:
    result = await habitat.run(
        ["git", *args],
        workdir=str(directory),
        env={"HOME": str(habitat.mounts["home"])},
    )
    assert result.exit_code == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture
async def mounted(
    tmp_path: Path,
) -> AsyncGenerator[tuple[WorkspaceManager, NativeHabitat, Volume, UUID7]]:
    owner = uuid7()
    source = Volume(owner_id=owner, storage=HostDirectory(tmp_path / "source"))
    home = Volume(
        owner_id=owner, usage="native", storage=HostDirectory(tmp_path / "home")
    )
    habitat = NativeHabitat(mode="native")
    async with source(), home():
        await habitat.prepare(source, home)
        yield a_workspace_manager(root=tmp_path), habitat, source, uuid7()


@pytest.fixture
async def repository(
    mounted: tuple[WorkspaceManager, NativeHabitat, Volume, UUID7],
) -> tuple[WorkspaceManager, NativeHabitat, Volume, UUID7]:
    _, habitat, source, _ = mounted
    await git(
        habitat, habitat.path(source), "init", "--initial-branch=main", "--template="
    )
    help_result = await habitat.run(
        ["git", "worktree", "add", "-h"], workdir=str(source.path)
    )
    if "relative-paths" not in help_result.stdout + help_result.stderr:
        pytest.skip("Git 2.48+ is required for relative worktree integration tests")
    (source.path / "tracked").write_text("committed\n")
    await git(habitat, habitat.path(source), "add", "tracked")
    await git(
        habitat,
        habitat.path(source),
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
    repository: tuple[WorkspaceManager, NativeHabitat, Volume, UUID7],
) -> None:
    manager, habitat, source, thread_id = repository
    destination = source.path / ".worktrees" / str(thread_id)
    original = await git(habitat, habitat.path(source), "rev-parse", "HEAD")
    (source.path / "tracked").write_text("source changes\n")
    await manager.worktree(habitat, source, thread_id)
    assert (destination / "tracked").read_text() == "committed\n"
    assert await git(habitat, destination, "rev-parse", "HEAD") == original
    assert await git(habitat, destination, "branch", "--show-current") == ""
    await git(habitat, destination, "switch", "-c", "my-work")
    (destination / "tracked").write_text("unfinished changes\n")
    (destination / "untracked").write_text("keep")
    await manager.worktree(habitat, source, thread_id, ref="no-longer-needed")
    assert await git(habitat, destination, "branch", "--show-current") == "my-work"
    assert (destination / "tracked").read_text() == "unfinished changes\n"
    assert (destination / "untracked").read_text() == "keep"
    assert (source.path / "tracked").read_text() == "source changes\n"
    assert (
        await git(habitat, habitat.path(source), "branch", "--show-current") == "main"
    )
    assert await git(habitat, habitat.path(source), "rev-parse", "HEAD") == original
    assert await git(habitat, source.path, "status", "--porcelain") == "M tracked"
    assert (source.path / ".git/info/exclude").read_text().count("/.worktrees/") == 1
    assert not (source.path / ".gitignore").exists()


async def test_worktree_survives_a_different_mount_root(
    repository: tuple[WorkspaceManager, NativeHabitat, Volume, UUID7],
    tmp_path: Path,
) -> None:
    manager, habitat, source, thread_id = repository
    destination = source.path / ".worktrees" / str(thread_id)
    await manager.worktree(habitat, source, thread_id)
    (destination / "untracked").write_text("keep")
    moved = tmp_path / "guest"
    moved.mkdir()
    shutil.move(source.path, moved / "source")
    guest_source = source.model_copy(
        update={"storage": HostDirectory(moved / "source")}
    )
    guest_destination = guest_source.path / ".worktrees" / str(thread_id)
    habitat.mounts["working"].clear()
    await habitat.prepare(guest_source)
    await manager.worktree(habitat, guest_source, thread_id)
    assert (
        await git(habitat, guest_destination, "status", "--porcelain") == "?? untracked"
    )
    assert (guest_destination / "untracked").read_text() == "keep"
    listing = await git(habitat, guest_source.path, "worktree", "list", "--porcelain")
    assert f"worktree {guest_destination}" in listing
    assert "prunable" not in listing


@pytest.mark.parametrize("ref", ["missing-revision", "--orphan", "HEAD;touch injected"])
async def test_invalid_revision_does_not_create_a_checkout(
    repository: tuple[WorkspaceManager, NativeHabitat, Volume, UUID7], ref: str
) -> None:
    manager, habitat, source, thread_id = repository
    destination = source.path / ".worktrees" / str(thread_id)
    with pytest.raises(HabitatError, match="Could not prepare Git worktree"):
        await manager.worktree(habitat, source, thread_id, ref=ref)
    assert not destination.exists()
    assert not (source.path / "injected").exists()


async def test_worktree_does_not_replace_existing_destination_files(
    repository: tuple[WorkspaceManager, NativeHabitat, Volume, UUID7],
) -> None:
    manager, habitat, source, thread_id = repository
    destination = source.path / ".worktrees" / str(thread_id)
    destination.mkdir(parents=True)
    (destination / "precious").write_text("keep")
    with pytest.raises(HabitatError):
        await manager.worktree(habitat, source, thread_id)
    assert (destination / "precious").read_text() == "keep"
    assert not (destination / ".git").exists()


async def test_unrelated_repository_is_not_reused(
    repository: tuple[WorkspaceManager, NativeHabitat, Volume, UUID7],
) -> None:
    manager, habitat, source, thread_id = repository
    destination = source.path / ".worktrees" / str(thread_id)
    destination.mkdir(parents=True)
    await git(habitat, destination, "init", "--template=")
    with pytest.raises(HabitatError, match="not a worktree"):
        await manager.worktree(habitat, source, thread_id)


@pytest.mark.parametrize("parent", [False, True])
async def test_worktree_directory_cannot_link_outside_the_volume(
    repository: tuple[WorkspaceManager, NativeHabitat, Volume, UUID7],
    tmp_path: Path,
    parent: bool,
) -> None:
    manager, habitat, source, thread_id = repository
    outside = tmp_path / "outside"
    outside.mkdir()
    destination = source.path / ".worktrees"
    if not parent:
        destination.mkdir()
        destination /= str(thread_id)
    destination.symlink_to(outside, target_is_directory=True)
    with pytest.raises(HabitatError, match="inside the project volume"):
        await manager.worktree(habitat, source, thread_id)
    assert not list(outside.iterdir())


@pytest.mark.parametrize("problem", ["blank", "subdirectory", "external-metadata"])
async def test_source_requires_its_own_mounted_repository(
    repository: tuple[WorkspaceManager, NativeHabitat, Volume, UUID7], problem: str
) -> None:
    manager, habitat, source, thread_id = repository
    destination = source.path / ".worktrees" / str(thread_id)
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
                habitat.path(source),
                "init",
                "--separate-git-dir",
                str(source.path.parent / "external-git"),
            )
    with pytest.raises(HabitatError):
        await manager.worktree(habitat, source, thread_id)
    assert not destination.exists()


async def test_worktree_starts_at_the_requested_revision(
    repository: tuple[WorkspaceManager, NativeHabitat, Volume, UUID7],
) -> None:
    manager, habitat, source, thread_id = repository
    destination = source.path / ".worktrees" / str(thread_id)
    initial = await git(habitat, habitat.path(source), "rev-parse", "HEAD")
    await git(habitat, habitat.path(source), "tag", "start-here")
    (source.path / "tracked").write_text("next version\n")
    await git(
        habitat,
        habitat.path(source),
        "-c",
        "user.name=Test User",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-am",
        "next",
    )
    await manager.worktree(habitat, source, thread_id, ref="start-here")
    assert await git(habitat, destination, "rev-parse", "HEAD") == initial
    assert (destination / "tracked").read_text() == "committed\n"


async def test_older_git_is_rejected_before_touching_repository_contents(
    mounted: tuple[WorkspaceManager, NativeHabitat, Volume, UUID7],
) -> None:
    manager, habitat, source, thread_id = mounted
    destination = source.path / ".worktrees" / str(thread_id)
    version = re.search(
        r"git version (\d+)\.(\d+)", await git(habitat, habitat.path(source), "version")
    )
    assert version is not None
    if tuple(map(int, version.groups())) >= (2, 48):
        pytest.skip("This check needs an installed Git older than 2.48")
    (source.path / "precious").write_text("keep")
    with pytest.raises(HabitatError, match=r"requires Git 2\.48"):
        await manager.worktree(habitat, source, thread_id)
    assert (source.path / "precious").read_text() == "keep"
    assert not (source.path / ".git").exists()
    assert not destination.exists()


async def test_concurrent_preparation_creates_one_checkout(
    repository: tuple[WorkspaceManager, NativeHabitat, Volume, UUID7],
) -> None:
    manager, habitat, source, thread_id = repository
    destination = source.path / ".worktrees" / str(thread_id)
    async with asyncio.TaskGroup() as tasks:
        for _ in range(3):
            tasks.create_task(manager.worktree(habitat, source, thread_id))
    listing = await git(
        habitat, habitat.path(source), "worktree", "list", "--porcelain"
    )
    assert listing.count(f"worktree {destination}\n") == 1


@pytest.mark.parametrize("problem", ["owner", "temporary", "unmounted", "home"])
async def test_invalid_volume_composition_is_rejected_before_git(
    mounted: tuple[WorkspaceManager, NativeHabitat, Volume, UUID7],
    monkeypatch: pytest.MonkeyPatch,
    problem: str,
) -> None:
    manager, habitat, source, thread_id = mounted
    match problem:
        case "owner":
            source = source.model_copy(update={"owner_id": None})
        case "temporary":
            source.ephemeral = True
        case "unmounted":
            del habitat.mounts["working"][source.id]
        case "home":
            habitat.mounts["home"] = None
    run = AsyncMock(return_value=CommandResult(stdout="", stderr="", exit_code=0))
    monkeypatch.setattr(habitat, "run", run)
    with pytest.raises(ValueError, match=r"[Ww]orktree"):
        await manager.worktree(habitat, source, thread_id)
    run.assert_not_called()


async def test_git_runs_with_guest_paths_and_the_mounted_owner_home(
    mounted: tuple[WorkspaceManager, NativeHabitat, Volume, UUID7],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, habitat, source, thread_id = mounted
    habitat.mounts["working"] = {
        source.id: PurePosixPath("/volumes/source"),
    }
    habitat.mounts["home"] = PurePosixPath("/volumes/profiles/sbx")
    run = AsyncMock(
        return_value=CommandResult(
            stdout="/volumes/source/.git\n", stderr="", exit_code=0
        )
    )
    monkeypatch.setattr(habitat, "run", run)
    await manager.worktree(habitat, source, thread_id, ref="release")
    call = run.call_args
    assert call is not None
    assert call.args[0][-3:] == [
        "/volumes/source",
        str(thread_id),
        "release",
    ]
    assert call.kwargs == {
        "workdir": "/volumes/source",
        "env": {"HOME": "/volumes/profiles/sbx"},
    }
