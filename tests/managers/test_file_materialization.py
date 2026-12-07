"""On-demand attachment copies remain available across runs of their owning thread."""

from dataclasses import replace
from io import BytesIO
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock

import anyio
import opendal
import pytest
from anyio.lowlevel import checkpoint
from fastapi import UploadFile
from pydantic_ai.workspaces import LocalWorkspaceBackend
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.datastructures import Headers
from uuid_utils.compat import uuid7
from websockets.asyncio.client import ClientConnection

from octomate.config.habitat import SbxHabitatConfig
from octomate.database import async_session
from octomate.habitat import NativeHabitat
from octomate.habitat.reh.client import RehClient, RpcValue
from octomate.habitat.reh.workspace import WorkspaceFileSystem
from octomate.habitat.sbx import SbxHabitat
from octomate.managers.files import FileManager
from octomate.managers.habitat import Invocation
from octomate.schemas.conversation import Conversation
from octomate.schemas.files import FileVariant
from octomate.schemas.thread import Thread
from octomate.schemas.volumes import Volume
from octomate.schemas.volumes.storage import HostDirectory
from octomate.schemas.workspaces import Workspace
from tests.support.managers import a_habitat_manager, a_thread, a_workspace_manager
from tests.support.users import a_user


@pytest.fixture(params=["native", "remote"])
async def destination(
    request: pytest.FixtureRequest,
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
) -> tuple[Invocation, Path]:
    owner = await a_user()
    thread_id = await a_thread()
    host = tmp_path / "unmounted"
    guest = tmp_path / "guest"
    cache_path = guest / "volumes/environments"
    cache_path.mkdir(parents=True)
    environments = Volume(
        owner_id=owner.id,
        usage="environments",
        storage=HostDirectory(host / "environments"),
    )
    workspace = Workspace(
        thread_id=thread_id,
        volume=Volume(owner_id=owner.id, storage=HostDirectory(host / "project")),
        environments=environments,
    )
    conversation = Conversation(thread_id=thread_id, agent_tentacle_id="test")
    if request.param == "native":
        native = NativeHabitat()
        native.mounts["environments"] = PurePosixPath(cache_path)
        return Invocation(
            id=uuid7(), conversation=conversation, workspace=workspace, habitat=native
        ), cache_path

    # Emulate the remote filesystem behind RPC; guest paths do not exist on core.
    async def call(channel: str, command: str, args: RpcValue) -> RpcValue:
        assert channel == "remoteFilesystem"
        assert isinstance(args, list)
        resource = args[0]
        assert isinstance(resource, dict)
        path = resource["path"]
        assert isinstance(path, str)
        target = guest / path.removeprefix("/")
        match command:
            case "realpath":
                return "/" + str(target.resolve().relative_to(guest))
            case "stat":
                info = target.stat()
                return {
                    "type": 2 if target.is_dir() else 1,
                    "size": info.st_size,
                    "ctime": 0,
                    "mtime": 0,
                }
            case "mkdir":
                target.mkdir()
            case "writeFile":
                data = args[1]
                assert isinstance(data, bytes)
                target.write_bytes(data)
            case "readFile":
                return target.read_bytes()
            case "delete":
                await LocalWorkspaceBackend(guest).remove(str(target))
            case _:
                raise ValueError(f"Unexpected filesystem operation: {command}")
        return None

    client = RehClient(
        AsyncMock(spec=ClientConnection), max_message_bytes=16 * 1024 * 1024
    )
    client.call = AsyncMock(side_effect=call)
    remote = SbxHabitat(
        config=SbxHabitatConfig(image="sandbox@sha256:" + "a" * 64),
        user_id=owner.id,
        host_path=host,
    )
    remote.rpc = AsyncMock(return_value=client)
    return Invocation(
        id=uuid7(), conversation=conversation, workspace=workspace, habitat=remote
    ), cache_path


@pytest.fixture
def files(tmp_path: Path) -> FileManager:
    return FileManager(
        storage=opendal.AsyncOperator("fs", root=str(tmp_path / "stored"))
    )


@pytest.fixture
async def stored(
    files: FileManager, destination: tuple[Invocation, Path]
) -> FileVariant:
    invocation, _ = destination
    return await files.write(
        UploadFile(
            BytesIO(bytes(range(256)) * 1024),
            filename="diagram.png",
            headers=Headers({"content-type": "image/png"}),
        ),
        owner_id=invocation.owner_id,
    )


async def test_materialize_is_on_demand_and_retained_for_the_thread(
    files: FileManager, stored: FileVariant, destination: tuple[Invocation, Path]
) -> None:
    invocation, cache_path = destination
    data = await files.read(stored.id, owner_id=invocation.owner_id)
    assert list(cache_path.iterdir()) == []
    materialized = await files.materialize(stored.id, invocation=invocation)
    assert materialized.relative_path.name == stored.name
    assert materialized.thread_id == invocation.thread_id
    assert invocation.workspace.environments is not None
    assert materialized.volume_id == invocation.workspace.environments.id
    assert materialized.file.media_type == "image/png"
    assert materialized.file.size == len(data)
    assert materialized.relative_path.parts[:2] == (
        "attachments",
        str(invocation.thread_id),
    )
    copy = cache_path / materialized.relative_path
    assert copy.read_bytes() == data
    copy.write_bytes(b"agent edits the retained copy")
    assert await files.read(stored.id, owner_id=invocation.owner_id) == data
    assert not invocation.workspace.volume.path.exists()
    assert invocation.workspace.environments is not None
    assert not invocation.workspace.environments.path.exists()


async def test_repeated_materialization_does_not_overwrite_an_earlier_copy(
    files: FileManager, stored: FileVariant, destination: tuple[Invocation, Path]
) -> None:
    invocation, cache_path = destination
    first = await files.materialize(stored.id, invocation=invocation)
    original = cache_path / first.relative_path
    original.write_bytes(b"retained changes")
    second = await files.materialize(stored.id, invocation=invocation)
    assert first.relative_path != second.relative_path
    assert original.read_bytes() == b"retained changes"
    assert (cache_path / second.relative_path).read_bytes() == await files.read(
        stored.id, owner_id=invocation.owner_id
    )


async def test_copy_survives_invocation_teardown_and_reentry(
    in_memory_engine: AsyncEngine,
    files: FileManager,
    tmp_path: Path,
) -> None:
    thread_id = await a_thread()
    async with async_session() as session:
        thread = await session.one(Thread, expressions=[Thread["id"] == thread_id])
    conversation = Conversation(thread_id=thread_id, agent_tentacle_id="test")
    manager = a_habitat_manager(a_workspace_manager(root=tmp_path / "volumes"))
    stored = await files.write(
        UploadFile(BytesIO(b"retained attachment"), filename="notes.txt"),
        owner_id=thread.owner_id,
    )
    async with manager.invoke(
        thread=thread, conversation=conversation, owner_id=thread.owner_id
    ) as first:
        materialized = await files.materialize(stored.id, invocation=first)
        assert first.workspace.environments is not None
        path = (
            first.habitat.path(first.workspace.environments)
            / materialized.relative_path
        )
    assert await anyio.Path(path).read_bytes() == b"retained attachment"
    async with manager.invoke(
        thread=thread, conversation=conversation, owner_id=thread.owner_id
    ) as second:
        assert second.id != first.id
        assert second.thread_id == materialized.thread_id
        assert second.workspace.environments is not None
        assert second.workspace.environments.id == materialized.volume_id
        assert (
            second.habitat.path(second.workspace.environments)
            / materialized.relative_path
            == path
        )
        assert await anyio.Path(path).read_bytes() == b"retained attachment"
    assert await anyio.Path(path).exists()
    assert (
        await files.read(stored.id, owner_id=thread.owner_id) == b"retained attachment"
    )


async def test_missing_or_foreign_file_never_creates_a_copy(
    files: FileManager, destination: tuple[Invocation, Path]
) -> None:
    invocation, cache_path = destination
    other = await a_user("other")
    foreign = await files.write(
        UploadFile(BytesIO(b"private"), filename="secret.txt"), owner_id=other.id
    )
    for file_id in (uuid7(), foreign.id):
        with pytest.raises(FileNotFoundError):
            await files.materialize(file_id, invocation=invocation)
    assert list(cache_path.iterdir()) == []


async def test_handle_rejects_paths_outside_its_volume(
    files: FileManager, stored: FileVariant, destination: tuple[Invocation, Path]
) -> None:
    invocation, _ = destination
    materialized = await files.materialize(stored.id, invocation=invocation)
    for path in ("/absolute", "../escape", "nested/../../escape", "."):
        with pytest.raises(ValueError, match="within their volume"):
            replace(materialized, relative_path=PurePosixPath(path))


async def test_failed_write_cleans_up_and_returns_no_handle(
    files: FileManager,
    stored: FileVariant,
    destination: tuple[Invocation, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invocation, cache_path = destination
    thread_directory = cache_path / "attachments" / str(invocation.thread_id)

    async def fail(path: str, data: bytes) -> None:
        (next(thread_directory.iterdir()) / PurePosixPath(path).name).write_bytes(
            data[:17]
        )
        raise OSError("transfer failed")

    backend = (
        WorkspaceFileSystem
        if isinstance(invocation.habitat, SbxHabitat)
        else LocalWorkspaceBackend
    )
    monkeypatch.setattr(backend, "write_bytes", AsyncMock(side_effect=fail))
    with pytest.raises(OSError, match="transfer failed"):
        await files.materialize(stored.id, invocation=invocation)
    assert list(thread_directory.iterdir()) == []


async def test_transfer_cancellation_shields_cleanup(
    files: FileManager,
    stored: FileVariant,
    destination: tuple[Invocation, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invocation, cache_path = destination
    backend = (
        WorkspaceFileSystem
        if isinstance(invocation.habitat, SbxHabitat)
        else LocalWorkspaceBackend
    )

    async def cancel(path: str, data: bytes) -> None:
        scope.cancel()
        await checkpoint()

    monkeypatch.setattr(backend, "write_bytes", AsyncMock(side_effect=cancel))
    with anyio.CancelScope() as scope:
        await files.materialize(stored.id, invocation=invocation)
        pytest.fail("A canceled transfer must not return a handle")
    assert (
        list((cache_path / "attachments" / str(invocation.thread_id)).iterdir()) == []
    )


async def test_preexisting_symlink_is_not_followed_or_removed(
    files: FileManager,
    stored: FileVariant,
    destination: tuple[Invocation, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    invocation, cache_path = destination
    allocation_id = uuid7()
    monkeypatch.setattr("octomate.managers.files.uuid7", lambda: allocation_id)
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / stored.name
    sentinel.write_bytes(b"unrelated file")
    directory = (
        cache_path / "attachments" / str(invocation.thread_id) / str(allocation_id)
    )
    directory.parent.mkdir(parents=True)
    directory.symlink_to(outside, target_is_directory=True)

    with pytest.raises(FileExistsError):
        await files.materialize(stored.id, invocation=invocation)
    assert directory.is_symlink()
    assert sentinel.read_bytes() == b"unrelated file"


async def test_corrupt_stored_content_never_creates_a_copy(
    files: FileManager, stored: FileVariant, destination: tuple[Invocation, Path]
) -> None:
    invocation, cache_path = destination
    await files.storage.write(stored.key, b"truncated")
    with pytest.raises(ValueError, match="differs from file metadata"):
        await files.materialize(stored.id, invocation=invocation)
    assert list(cache_path.iterdir()) == []


async def test_thread_directory_cannot_redirect_outside_the_allocation(
    files: FileManager, stored: FileVariant, destination: tuple[Invocation, Path]
) -> None:
    invocation, cache_path = destination
    outside = cache_path.parent / "outside"
    outside.mkdir()
    directory = cache_path / "attachments" / str(invocation.thread_id)
    directory.parent.mkdir()
    directory.symlink_to(outside, target_is_directory=True)

    with pytest.raises(PermissionError, match="outside its allocation"):
        await files.materialize(stored.id, invocation=invocation)
    assert directory.is_symlink()
    assert list(outside.iterdir()) == []


async def test_without_cache_fails_before_materialization(
    files: FileManager, stored: FileVariant, destination: tuple[Invocation, Path]
) -> None:
    invocation, cache_path = destination
    invocation = replace(
        invocation, workspace=replace(invocation.workspace, environments=None)
    )
    with pytest.raises(ValueError, match="owned environments volume"):
        await files.materialize(stored.id, invocation=invocation)
    assert list(cache_path.iterdir()) == []
