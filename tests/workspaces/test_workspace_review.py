"""Review current Git state through the owner-only workspace connection."""

import os
import shutil
from dataclasses import replace
from pathlib import Path

import pytest
from uuid_utils.compat import uuid7

from octomate.habitat.native import NativeHabitat
from tests.workspaces.test_workspace_files import WorkspaceClient, receive, send
from tests.workspaces.test_workspace_files import workspace_client as workspace_client
from tests.workspaces.test_worktree_preparation import git

pytestmark = pytest.mark.parametrize("workspace_client", ["native"], indirect=True)


@pytest.fixture(autouse=True)
def git_runtime(workspace_client: WorkspaceClient) -> None:
    habitat = workspace_client.pool.residences[workspace_client.user.id].habitat
    assert isinstance(habitat, NativeHabitat)
    directory = os.environ.get("NATIVE_TEST_REH")
    if not directory:
        node = shutil.which("node")
        if node is None:
            pytest.skip("Git review requires Node from REH or PATH")
        directory = str(Path(node).parent)
    habitat.config = habitat.config.model_copy(update={"reh_dir": Path(directory)})


async def test_update_selected_changes(workspace_client: WorkspaceClient) -> None:
    c = workspace_client
    repo = c.root / "clone"
    repo.mkdir()
    habitat = NativeHabitat(mode="native")
    await git(habitat, repo, "init", "-b", "main", "--template=")
    name = "-[a]\nfile"
    file = repo / name
    file.write_text("base")
    (repo / "keep").write_text("keep")
    volume = str(c.project.volume_id)
    with c.http.websocket_connect(c.url) as socket:
        assert receive(socket) == ([200], None)

        def update(action: str, scope: str, *paths: str, denied: bool = False) -> None:
            send(
                socket,
                1,
                "update",
                [
                    volume,
                    {
                        "repository": "clone",
                        "action": action,
                        "scope": scope,
                        "paths": [*paths],
                    },
                ],
                channel="git",
            )
            header, result = receive(socket)
            assert header == [202 if denied else 201, 1], result

        update("stage", "untracked", name, "missing", denied=True)
        assert not await git(habitat, repo, "ls-files")
        update("stage", "untracked", name, "keep")
        update("unstage", "staged", "keep")
        assert await git(habitat, repo, "show", ":" + name) == "base"
        assert not await git(habitat, repo, "ls-files", "keep")
        await git(
            habitat,
            repo,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "-m",
            "base",
        )
        file.write_text("index")
        update("stage", "unstaged", name)
        file.write_text("working")
        update("discard", "staged", name, denied=True)
        update("discard", "untracked", name, denied=True)
        assert file.read_text() == "working"
        update("discard", "unstaged", name)
        assert file.read_text() == "index"
        update("unstage", "staged", name)
        assert file.read_text() == "index"
        assert await git(habitat, repo, "show", ":" + name) == "base"
        file.unlink()
        update("discard", "unstaged", name)
        assert file.read_text() == "base"
        await git(habitat, repo, "mv", "--", name, "after")
        update("unstage", "staged", "after")
        assert not await git(habitat, repo, "diff", "--cached")
        update("discard", "untracked", "after", "keep", denied=True)
        update("discard", "untracked", "../keep", denied=True)
        update("discard", "untracked", "after")
        assert not (repo / "after").exists()
        assert (repo / "keep").read_text() == "keep"


async def test_status_then_selected_diff(workspace_client: WorkspaceClient) -> None:
    c = workspace_client
    c.principal.scopes = ["api:read"]
    repository = c.root / "a clone"
    repository.mkdir()
    habitat = NativeHabitat(mode="native")
    await git(habitat, repository, "init", "-b", "main", "--template=")
    name = "-[a] file.txt"
    file = repository / name
    file.write_text("head\ncontext\n")
    (repository / "before").write_text("renamed\n")
    (repository / "deleted").write_text("gone\n")
    await git(habitat, repository, "add", ".")
    await git(
        habitat,
        repository,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.org",
        "commit",
        "-m",
        "base",
    )
    file.write_text("index\ncontext\n")
    await git(habitat, repository, "mv", "before", "after")
    await git(habitat, repository, "add", "--", name)
    file.write_text("working\nextra\ncontext\n")
    (repository / "deleted").unlink()
    (repository / "new\nfile").write_text("untracked\n")
    (repository / "image").write_bytes(b"\0binary")
    index = repository / ".git/index"
    stamp = index.stat().st_mtime_ns
    volume = str(c.project.volume_id)
    with c.http.websocket_connect(c.url) as socket:
        assert receive(socket) == ([200], None)
        send(
            socket,
            2,
            "update",
            [
                volume,
                {
                    "repository": "a clone",
                    "action": "stage",
                    "scope": "untracked",
                    "paths": ["image"],
                },
            ],
            channel="git",
        )
        header, error = receive(socket)
        assert header == [202, 2]
        assert isinstance(error, dict)
        assert error["code"] == "NoPermissions"
        send(socket, 1, "changes", [volume], channel="git")
        assert receive(socket) == (
            [201, 1],
            [
                {
                    "repository": "a clone",
                    "branch": "main",
                    "files": [
                        {
                            "status": "MM",
                            "path": name,
                            "original": None,
                            "staged": {"additions": 1, "deletions": 1},
                            "unstaged": {"additions": 2, "deletions": 1},
                        },
                        {
                            "status": "R ",
                            "path": "after",
                            "original": "before",
                            "staged": {"additions": 0, "deletions": 0},
                        },
                        {
                            "status": " D",
                            "path": "deleted",
                            "original": None,
                            "unstaged": {"additions": 0, "deletions": 1},
                        },
                        {"status": "??", "path": "image", "original": None},
                        {"status": "??", "path": "new\nfile", "original": None},
                    ],
                }
            ],
        )
        for path, scope, expected in [
            (name, "staged", "-head\n+index\n context"),
            (name, "unstaged", "-index\n+working\n+extra\n context"),
            ("deleted", "unstaged", "-gone"),
            ("after", "staged", "rename from before\nrename to after"),
            ("new\nfile", "untracked", "+untracked"),
            ("image", "untracked", "Binary files"),
        ]:
            send(
                socket,
                2,
                "diff",
                [
                    volume,
                    {
                        "repository": "a clone",
                        "scope": scope,
                        "path": path,
                        "original": "before" if path == "after" else None,
                    },
                ],
                channel="git",
            )
            header, patch = receive(socket)
            assert header == [201, 2], patch
            assert isinstance(patch, str)
            assert expected in patch
        file.write_text("index\ncontext\n")
        send(
            socket,
            3,
            "diff",
            [volume, {"repository": "a clone", "scope": "unstaged", "path": name}],
            channel="git",
        )
        assert receive(socket) == ([201, 3], "")
    assert index.stat().st_mtime_ns == stamp


async def test_ignored_entries_follow_git_in_each_open_folder(
    workspace_client: WorkspaceClient,
) -> None:
    c = workspace_client
    c.principal.scopes = ["api:read"]
    volume = str(c.project.volume_id)
    repo = c.root / "a clone"
    src = repo / "src"
    src.mkdir(parents=True)
    await git(NativeHabitat(mode="native"), repo, "init", "--template=")
    (repo / "tracked.log").touch()
    await git(NativeHabitat(mode="native"), repo, "add", "tracked.log")
    (repo / ".gitignore").write_text("*.log\ncache/\n")
    (repo / "cache").mkdir()
    (repo / "-new\nfile.log").touch()
    (src / ".gitignore").write_text("!keep.log\n*.tmp\n")
    for name in ("keep.log", "omit.log", "omit.tmp"):
        (src / name).touch()
    with c.http.websocket_connect(c.url) as socket:
        assert receive(socket) == ([200], None)
        for directory, expected in [
            (".", []),
            ("a clone", ["-new\nfile.log", "cache"]),
            ("a clone/src", ["omit.log", "omit.tmp"]),
        ]:
            send(socket, 1, "ignored", [volume, directory], channel="git")
            assert receive(socket) == ([201, 1], expected)
        (repo / ".gitignore").unlink()
        send(socket, 2, "ignored", [volume, "a clone"], channel="git")
        assert receive(socket) == ([201, 2], [])


async def test_review_stays_in_workspace(
    workspace_client: WorkspaceClient, tmp_path: Path
) -> None:
    c = workspace_client
    volume = str(c.project.volume_id)
    habitat = NativeHabitat(mode="native")
    await git(habitat, c.root.parent, "init", "--template=")
    (c.root / "escape").symlink_to(tmp_path)
    with c.http.websocket_connect(c.url) as socket:
        assert receive(socket) == ([200], None)
        send(socket, 1, "changes", [volume], channel="git")
        assert receive(socket) == ([201, 1], [])
        await git(habitat, c.root, "init", "--template=")
        send(socket, 2, "changes", [str(uuid7())], channel="git")
        assert receive(socket)[0] == [202, 2]
        for directory in ("..", ".git", "escape", "/outside"):
            send(socket, 2, "ignored", [volume, directory], channel="git")
            assert receive(socket)[0] == [202, 2]
        for repo, path in [
            ("..", "outside"),
            (".", "../outside"),
            (".", "escape"),
            ("escape", "x"),
            (".", ".git/config"),
        ]:
            send(
                socket,
                3,
                "diff",
                [volume, {"repository": repo, "scope": "untracked", "path": path}],
                channel="git",
            )
            header, error = receive(socket)
            assert header == [202, 3]
            assert isinstance(error, dict)
            assert error["code"] == "NoPermissions"
        await git(habitat, c.root, "config", "filter.unsafe.clean", "false")
        send(socket, 4, "changes", [volume], channel="git")
        assert receive(socket)[0] == [202, 4]


async def test_review_uses_thread_checkout(workspace_client: WorkspaceClient) -> None:
    c = workspace_client
    async with c.app.workspaces.connect("native", c.thread, c.user.id) as workspace:
        habitat = workspace.habitat
        await git(habitat, c.root, "init", "--template=")
        await git(
            habitat,
            c.root,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "--allow-empty",
            "-m",
            "base",
        )
        checkout = c.root / ".worktrees" / str(c.thread.id)
        await git(habitat, c.root, "worktree", "add", "--detach", str(checkout))
        (c.root / "main").write_text("main only")
        (checkout / "thread").write_text("thread only")
        filesystem = await replace(
            workspace, storage=replace(workspace.storage, worktree=True)
        ).filesystem()
        result = await filesystem.git_call("changes", [str(c.project.volume_id)])
        assert isinstance(result, list)
        assert isinstance(result[0], dict)
        assert result[0]["files"] == [
            {"status": "??", "path": "thread", "original": None}
        ]
        (checkout / ".gitignore").write_text("thread\n")
        assert await filesystem.git_call(
            "ignored", [str(c.project.volume_id), "."]
        ) == ["thread"]


async def test_root_and_nested_repository_statistics(
    workspace_client: WorkspaceClient,
) -> None:
    c = workspace_client
    nested = c.root / "clone"
    nested.mkdir()
    async with c.app.workspaces.connect("native", c.thread, c.user.id) as workspace:
        habitat = workspace.habitat
        await git(habitat, c.root, "init", "--template=")
        await git(habitat, nested, "init", "--template=")
        name = "图\tA\nB"
        (nested / name).write_bytes(b"\x00binary")
        await git(habitat, nested, "add", "--", name)
        (c.root / "root").write_text("root\n")
        filesystem = await workspace.filesystem()
        result = await filesystem.git_call("changes", [str(c.project.volume_id)])
        assert isinstance(result, list)
        root, clone = result
        assert isinstance(root, dict)
        assert isinstance(clone, dict)
        assert root["repository"] == "."
        assert root["files"] == [{"status": "??", "path": "root", "original": None}]
        assert clone["repository"] == "clone"
        assert clone["files"] == [
            {"status": "A ", "path": name, "original": None, "staged": {"binary": True}}
        ]


async def test_patch_limits_do_not_block_status(
    workspace_client: WorkspaceClient,
) -> None:
    c = workspace_client
    await git(NativeHabitat(mode="native"), c.root, "init", "--template=")
    (c.root / "lines").write_text("text\n" * 10001)
    (c.root / "bytes").write_text("x" * 2**20)
    volume = str(c.project.volume_id)
    with c.http.websocket_connect(c.url) as socket:
        assert receive(socket) == ([200], None)
        for path in ("lines", "bytes"):
            send(
                socket,
                1,
                "diff",
                [volume, {"repository": ".", "path": path, "scope": "untracked"}],
                channel="git",
            )
            header, error = receive(socket)
            assert header == [202, 1]
            assert isinstance(error, dict)
            assert error["code"] == "EntryTooLarge"
        send(socket, 2, "changes", [volume], channel="git")
        assert receive(socket)[0] == [201, 2]
