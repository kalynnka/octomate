"""Search the selected roots over the habitat's streaming process connection."""

import asyncio
import json
import os
import shutil
from contextlib import aclosing
from pathlib import Path

import pytest
from pydantic import ValidationError
from uuid_utils.compat import uuid7

from octomate.config.habitat import NativeHabitatConfig
from octomate.habitat.native import NativeHabitat
from octomate.habitat.reh.filesystem import RemoteFileSystem
from octomate.schemas.workspaces.filesystem import WorkspaceFileSystem
from octomate.schemas.workspaces.schema import (
    SearchComplete,
    SearchMatch,
    SearchRequest,
)
from tests.habitat.test_reh_process import TerminalPeer
from tests.habitat.test_reh_process import peer as peer


@pytest.fixture
def filesystem(peer: TerminalPeer, tmp_path: Path) -> WorkspaceFileSystem:
    if installed := os.environ.get("NATIVE_TEST_REH"):
        directory = Path(installed)
    else:
        rg = shutil.which("rg")
        if not rg:
            pytest.skip("Workspace search requires ripgrep")
        directory = tmp_path / "reh"
        package = directory / "node_modules/@vscode/ripgrep-universal"
        package.mkdir(parents=True)
        (package / "index.js").write_text(f"exports.rgPath = {json.dumps(rg)}")
        (directory / "node").symlink_to(peer.node)
    habitat = NativeHabitat(
        mode="native", config=NativeHabitatConfig(reh_dir=directory)
    )
    roots = {uuid7(): str(tmp_path / name) for name in ("first", "second root")}
    for root in roots.values():
        Path(root).mkdir()
    return WorkspaceFileSystem(
        habitat, RemoteFileSystem(peer.client), roots, writable=False
    )


def test_search_request_scope() -> None:
    for query in ("", "a\nb", "a\x00b", "x" * 257):
        with pytest.raises(ValidationError):
            SearchRequest(query=query)
    with pytest.raises(ValidationError):
        SearchRequest.model_validate({"query": "a", "roots": {"other": "/outside"}})


async def test_search_selected_roots(
    filesystem: WorkspaceFileSystem, tmp_path: Path
) -> None:
    (volume, first), (other, second) = filesystem.roots.items()
    folder = Path(first) / "nested"
    folder.mkdir()
    (folder / "a.txt").write_bytes(b"line\n" * 15000 + "中🚢 A.b a.b axb\r\n".encode())
    (Path(second) / "a.txt").write_text("\ufeffa.b")
    (Path(first) / ".gitignore").write_text("ignored.txt\n")
    (folder / "ignored.txt").write_text("a.b")
    (folder / "excluded.txt").write_text("a.b")
    (folder / "other.py").write_text("a.b")
    (folder / "binary.txt").write_bytes(b"a.b" + b"x" * 100000 + b"\0")
    (folder / "invalid.txt").write_bytes(b"a.b\xff")
    (folder / "large.txt").write_bytes(b"a.b" + b"x" * (5 * 1024 * 1024))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "outside.txt").write_text("a.b")
    (folder / "link.txt").symlink_to(outside / "outside.txt")
    (folder / "link").symlink_to(outside)
    for name in (".git", ".worktrees"):
        (folder / name).mkdir()
        (folder / name / "hidden.txt").write_text("a.b")
    query = SearchRequest(query="a.b", include=["*.txt"], exclude=["nested/ex*.txt"])
    events = [event async for event in filesystem.search(query)]
    assert events[-1] == SearchComplete(
        type="complete",
        matches=3,
        files=2,
        oversized=1,
        max_file_bytes=5242880,
        truncated=False,
    )
    assert [
        (e.resource.path, e.line, e.start, e.end, e.preview)
        for e in events
        if isinstance(e, SearchMatch)
    ] == [
        (f"/{volume}/nested/a.txt", 15001, 4, 7, "中🚢 A.b a.b axb"),
        (f"/{volume}/nested/a.txt", 15001, 8, 11, "中🚢 A.b a.b axb"),
        (f"/{other}/a.txt", 1, 0, 3, "a.b"),
    ]


@pytest.mark.parametrize("extra", [0, 1])
async def test_workspace_match_limit(
    filesystem: WorkspaceFileSystem, extra: int
) -> None:
    first, second = map(Path, filesystem.roots.values())
    (first / "first").write_text("aA" * 999)
    (second / "second").write_text("A" * (1 + extra))
    request = SearchRequest(query="A", case_sensitive=True)
    events = [event async for event in filesystem.search(request)]
    assert len(events) == 1001
    match = events[998]
    assert isinstance(match, SearchMatch)
    assert match.start == 1997
    assert match.preview_start == 1917
    assert match.preview == "A" + "aA" * 40
    summary = events[-1]
    assert isinstance(summary, SearchComplete)
    assert summary.matches == 1000
    assert summary.files == 2
    assert summary.truncated is bool(extra)


async def test_complete_without_matches(filesystem: WorkspaceFileSystem) -> None:
    root = Path(next(iter(filesystem.roots.values())))
    (root / "sample.txt").write_text("other")
    events = [
        event async for event in filesystem.search(SearchRequest(query="missing"))
    ]
    (summary,) = events
    assert isinstance(summary, SearchComplete)
    assert summary.matches == summary.files == 0
    assert not summary.truncated


async def test_cancel_search(
    filesystem: WorkspaceFileSystem, peer: TerminalPeer
) -> None:
    root = Path(next(iter(filesystem.roots.values())))
    (root / "many.txt").write_text("find " * 50000)
    started = asyncio.Event()

    async def search() -> None:
        async with aclosing(filesystem.search(SearchRequest(query="find"))) as stream:
            assert isinstance(await anext(stream), SearchMatch)
            started.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(search())
    await asyncio.wait_for(started.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert peer.process is not None
    assert peer.process.returncode is not None


async def test_native_search(tmp_path: Path) -> None:
    directory = os.environ.get("NATIVE_TEST_REH")
    if not directory:
        pytest.skip("Set NATIVE_TEST_REH to exercise the bundled search runtime")
    habitat = NativeHabitat(
        mode="native",
        config=NativeHabitatConfig(reh_dir=Path(directory)),
        host_path=tmp_path,
    )
    volume = uuid7()
    (tmp_path / "file.txt").write_text("native result")
    try:
        filesystem = WorkspaceFileSystem(
            habitat,
            RemoteFileSystem(await habitat.rpc()),
            {volume: str(tmp_path)},
            writable=False,
        )
        events = [e async for e in filesystem.search(SearchRequest(query="native"))]
        match, summary = events
        assert isinstance(match, SearchMatch)
        assert match.resource.path == f"/{volume}/file.txt"
        assert isinstance(summary, SearchComplete)
        assert summary.matches == 1
    finally:
        await habitat.stop()
