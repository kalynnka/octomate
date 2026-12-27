"""Workspace resolution uses upstream RPC and the upstream missing-path resolver."""

import asyncio
import sys
from pathlib import PurePosixPath
from unittest.mock import AsyncMock, PropertyMock

import acp
import anyio
import pytest
from pydantic_ai.workspaces import WorkspaceTimeoutError
from uuid_utils.compat import uuid7

from octomate.config.habitat import SbxHabitatConfig
from octomate.habitat.base import ManagedHabitat
from octomate.habitat.reh.client import RehCallError, RehFailure
from octomate.habitat.reh.commands import RemoteCommands
from octomate.habitat.reh.filesystem import RemoteFileSystem
from octomate.habitat.reh.workspace import RehWorkspaceBackend
from octomate.habitat.sbx import SbxHabitat
from octomate.tentacles.acp.workspace import AcpWorkspace
from tests.habitat.test_contracts import IMAGE
from tests.habitat.test_reh_process import TerminalPeer
from tests.habitat.test_reh_process import peer as peer


@pytest.fixture
def habitat(peer: TerminalPeer, monkeypatch: pytest.MonkeyPatch) -> SbxHabitat:
    owner = SbxHabitat(
        mode="hosted",
        config=SbxHabitatConfig(image=IMAGE),
        user_id=uuid7(),
        host_path=peer.directory,
    )
    owner.mounts["home"] = PurePosixPath(peer.directory)
    owner.rpc = AsyncMock(return_value=peer.client)
    monkeypatch.setattr(
        SbxHabitat,
        "reh_directory",
        PropertyMock(return_value=PurePosixPath(peer.node).parent),
    )

    async def strict_realpath(self: RemoteFileSystem, path: str) -> str:
        self.resource(path)
        return str(await anyio.Path(path).resolve(strict=True))

    monkeypatch.setattr(RemoteFileSystem, "realpath", strict_realpath)
    return owner


async def check_workspace_realpaths(
    habitat: ManagedHabitat, root: PurePosixPath
) -> None:
    node = str(habitat.reh_directory / "node")
    async with habitat.resident(
        node,
        "-e",
        "const fs=require('node:fs'); const p=require('node:path'); const r=process.argv[1]; "
        "fs.mkdirSync(p.join(r,'a/b'),{recursive:true}); "
        "fs.writeFileSync(p.join(r,'file.txt'),'existing'); "
        "for(const [name,target] of [['inside-link','missing-target'],"
        "['outside-link','../outside/missing'],['alias','a/b']]) "
        "fs.symlinkSync(target,p.join(r,name));",
        str(root),
        workdir=str(habitat.reh_workdir),
    ) as process:
        await process.send_eof()
    for path, expected in (
        ("file.txt", root / "file.txt"),
        ("new.txt", root / "new.txt"),
        ("nested/missing/new.txt", root / "nested/missing/new.txt"),
        ("inside-link/new.txt", root / "missing-target/new.txt"),
        ("outside-link/new.txt", root.parent / "outside/missing/new.txt"),
        ("alias/new.txt", root / "a/b/new.txt"),
        ("alias/..", root / "a"),
        ("space ' quote\nnew.txt", root / "space ' quote\nnew.txt"),
    ):
        async with asyncio.timeout(10):
            assert await habitat.realpath(str(root / path)) == str(expected)
    guard = AcpWorkspace(habitat, str(root))
    assert await guard.path(str(root / "inside-link/new.txt")) == str(
        root / "missing-target/new.txt"
    )
    with pytest.raises(acp.RequestError):
        await guard.path(str(root / "outside-link/new.txt"))


async def check_workspace_filesystem(
    habitat: ManagedHabitat, root: PurePosixPath
) -> None:
    client = await habitat.rpc()
    await RemoteFileSystem(client).mkdir(str(root))
    files = RehWorkspaceBackend(habitat, str(root))
    assert await files.working_dir() == str(root)
    data = bytes(range(256)) * 1024
    path = str(root / "nested/file")
    await files.write_bytes(path, data)
    assert await files.read_bytes(path) == data
    assert (await files.stat(path)).size == len(data)
    await files.make_dir(str(root / "nested/deep"))
    await files.make_dir(str(root / "nested/deep"))
    async with habitat.resident(
        str(habitat.reh_directory / "node"),
        "-e",
        "const f=require('node:fs');const p=require('node:path');const r=process.argv[1];"
        "for(const [n,t] of [['alias','nested/file'],['loop','loop'],['root-link','.'],"
        "['dangling','absent/target']])f.symlinkSync(t,p.join(r,n));",
        str(root),
        workdir=str(root),
    ) as stream:
        await stream.send_eof()
    await files.write_bytes(str(root / "alias"), b"through-link")
    assert await files.read_bytes(path) == b"through-link"
    assert not await files.exists(str(root / "dangling"))
    await files.write_bytes(str(root / "dangling"), b"created-target")
    assert await files.read_bytes(str(root / "absent/target")) == b"created-target"
    entries = {entry.name: entry for entry in await files.list_dir(str(root))}
    assert "loop" in entries
    assert not entries["loop"].is_dir
    assert entries["nested"].is_dir
    for target in (str(root), str(root.parent), "/"):
        with pytest.raises(ValueError, match="workspace root"):
            await files.remove(target)
    await files.remove(str(root / "root-link"))
    assert await files.exists(str(root))
    await files.remove(str(root / "nested"))
    assert not await files.exists(path)
    with pytest.raises(FileNotFoundError):
        await files.read_bytes(path)
    with pytest.raises(IsADirectoryError):
        await files.read_bytes(str(root))
    with pytest.raises(NotADirectoryError):
        await files.list_dir(str(root / "absent/target"))


async def test_existing_path_does_not_launch_a_process(
    habitat: SbxHabitat, peer: TerminalPeer
) -> None:
    assert await habitat.realpath(str(peer.directory)) == str(peer.directory.resolve())
    assert peer.launch is None


async def test_upstream_resolver_and_existing_guard(habitat: SbxHabitat) -> None:
    await check_workspace_realpaths(habitat, PurePosixPath(habitat.host_path))


async def test_dotdot_is_resolved_after_following_the_link(
    habitat: SbxHabitat, peer: TerminalPeer, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = anyio.Path(peer.directory / "a/b")
    await target.mkdir(parents=True)
    await anyio.Path(peer.directory / "alias").symlink_to(
        target, target_is_directory=True
    )
    strict = AsyncMock(return_value=str(peer.directory))
    monkeypatch.setattr(RemoteFileSystem, "realpath", strict)
    assert await habitat.realpath(str(peer.directory / "alias/..")) == str(
        peer.directory / "a"
    )
    strict.assert_not_awaited()


@pytest.mark.parametrize("name", ["NoPermissions", "Unknown"])
async def test_other_errors_do_not_run_the_resolver(
    habitat: SbxHabitat, peer: TerminalPeer, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setattr(
        RemoteFileSystem,
        "realpath",
        AsyncMock(
            side_effect=PermissionError("denied")
            if name == "NoPermissions"
            else OSError("denied")
        ),
    )
    with pytest.raises(PermissionError if name == "NoPermissions" else OSError):
        await habitat.realpath(str(peer.directory))
    assert peer.launch is None


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("EntryNotFound", FileNotFoundError),
        ("EntryExists", FileExistsError),
        ("EntryNotADirectory", NotADirectoryError),
        ("EntryIsADirectory", IsADirectoryError),
        ("NoPermissions", PermissionError),
        ("EntryWriteLocked", PermissionError),
        ("Unknown", OSError),
    ],
)
async def test_filesystem_errors_preserve_builtin_types(
    peer: TerminalPeer, name: str, expected: type[OSError]
) -> None:
    peer.client.call = AsyncMock(
        side_effect=RehCallError(
            RehFailure(name=f"{name} (FileSystemError)", message="filesystem failure")
        )
    )
    with pytest.raises(expected):
        await RemoteFileSystem(peer.client).stat(str(peer.directory))


async def test_relative_path_is_rejected(
    habitat: SbxHabitat, peer: TerminalPeer
) -> None:
    with pytest.raises(ValueError, match="absolute"):
        await habitat.realpath("relative.txt")
    assert peer.launch is None


async def test_resolver_commands_preserve_output_and_nonzero_status(
    peer: TerminalPeer,
) -> None:
    commands = RemoteCommands(peer.client, peer.node, str(peer.directory))
    result = await commands.run(
        [
            sys.executable,
            "-c",
            "import sys; print('output'); sys.stderr.buffer.write(b'x'*70000+b'\\xff\\n'); sys.exit(7)",
        ]
    )
    assert result.exit_code == 7
    assert result.stdout == "output\n"
    assert result.stderr == "x" * 70000 + "\ufffd\n"


async def test_missing_resolver_command_reports_failure(peer: TerminalPeer) -> None:
    commands = RemoteCommands(peer.client, peer.node, str(peer.directory))
    result = await commands.run(["/missing/octomate-command"])
    assert result.exit_code == 127
    assert result.stderr


async def test_resolver_command_timeout_retains_output_and_reaps_child(
    peer: TerminalPeer,
) -> None:
    commands = RemoteCommands(peer.client, peer.node, str(peer.directory))
    with pytest.raises(WorkspaceTimeoutError) as failure:
        await commands.run(
            "printf before; printf problem >&2; exec sleep 30", shell=True, timeout=0.5
        )
    assert failure.value.stdout == "before"
    assert failure.value.stderr == "problem"
    assert peer.process is not None
    assert peer.process.returncode is not None
