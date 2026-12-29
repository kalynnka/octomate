"""On-demand attachment copies remain available across runs of their owning thread."""

import os
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import replace
from io import BytesIO
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock, Mock

import anyio
import opendal
import pytest
from anyio.lowlevel import checkpoint
from fastapi import UploadFile
from pydantic_ai import AgentRunResult, AgentRunResultEvent
from pydantic_ai.workspaces import LocalWorkspaceBackend
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.datastructures import Headers
from uuid_utils.compat import uuid7
from websockets.asyncio.client import ClientConnection

from octomate.config.habitat import SbxHabitatConfig
from octomate.database import async_session
from octomate.habitat import HabitatError, NativeHabitat
from octomate.habitat.reh.client import RehClient, RpcValue
from octomate.habitat.reh.filesystem import FileType
from octomate.habitat.reh.workspace import RehFileStream
from octomate.habitat.sbx import SbxHabitat
from octomate.managers.files import FileManager, prefetch
from octomate.managers.invocation import Invocation, RunInterrupted
from octomate.managers.user import UserManager
from octomate.nerve import Nerve
from octomate.schemas.conversation import Conversation
from octomate.schemas.files import File, FileVariant
from octomate.schemas.project import Project
from octomate.schemas.segments import (
    FileData,
    FileSegment,
    HabitatFileData,
    StoredFileData,
    TextSegment,
)
from octomate.schemas.thread import Thread, ThreadKey, ThreadMessage
from octomate.schemas.user import HabitatPreferences, UserProfile
from octomate.schemas.volumes import Volume
from octomate.schemas.volumes.storage import HostDirectory
from octomate.schemas.workspaces import Workspace, WorkspaceVolumes
from octomate.types.files import AsyncFileStream
from tests.support.agents import FakeAgent
from tests.support.managers import (
    FakeUserManager,
    a_thread,
    a_thread_manager,
    a_workspace_manager,
    an_invocation_manager,
)
from tests.support.users import a_user


@pytest.fixture(params=["native", "remote"])
async def destination(
    request: pytest.FixtureRequest,
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
) -> AsyncGenerator[tuple[Invocation, Path]]:
    owner = await a_user()
    thread_id = await a_thread()
    host = tmp_path / "unmounted"
    guest = tmp_path / "guest"
    attachments_path = guest / "volumes/attachments"
    attachments_path.mkdir(parents=True)
    attachments = Volume(
        owner_id=owner.id,
        usage="attachments",
        storage=HostDirectory(host / "attachments"),
    )
    storage = WorkspaceVolumes(
        thread_id=thread_id,
        volume=Volume(owner_id=owner.id, storage=HostDirectory(host / "project")),
        attachments=attachments,
    )
    conversation = Conversation(thread_id=thread_id, agent_tentacle_id="test")
    if request.param == "native":
        native = NativeHabitat(mode="native")
        native.mounts["attachments"] = PurePosixPath(attachments_path)
        yield (
            Invocation(
                id=uuid7(),
                conversation=conversation,
                workspace=Workspace(storage, native),
            ),
            attachments_path,
        )
        return

    # Emulate short reads and writes behind RPC. Guest paths do not exist on core.
    descriptors: set[int] = set()

    async def call(channel: str, command: str, args: RpcValue) -> RpcValue:
        assert channel == "remoteFilesystem"
        assert isinstance(args, list)
        if command in {"read", "write", "close"}:
            fd = args[0]
            assert isinstance(fd, int)
            assert fd in descriptors
            if command == "close":
                os.close(fd)
                descriptors.remove(fd)
                return None
            position = args[1]
            assert isinstance(position, int)
            if command == "read":
                length = args[2]
                assert isinstance(length, int)
                assert 0 < length <= 65536
                content = os.pread(fd, min(length, 49152), position)
                return [content, len(content)]
            data = args[2]
            assert isinstance(data, bytes)
            assert len(data) <= 65536
            assert args[3:] == [0, len(data)]
            return os.pwrite(fd, data[:49152], position)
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
                    "type": (FileType.DIRECTORY if target.is_dir() else FileType.FILE)
                    | (FileType.SYMBOLIC_LINK if target.is_symlink() else 0),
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
            case "open":
                options = args[1]
                assert isinstance(options, dict)
                flags = (
                    os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                    if options["create"]
                    else os.O_RDONLY
                )
                fd = os.open(target, flags)
                descriptors.add(fd)
                return fd
            case "delete":
                await LocalWorkspaceBackend(guest).remove(str(target))
            case _:
                raise ValueError(f"Unexpected filesystem operation: {command}")
        return None

    client = RehClient(AsyncMock(spec=ClientConnection), max_message_bytes=65536 + 1024)
    client.call = AsyncMock(side_effect=call)
    remote = SbxHabitat(
        mode="hosted",
        config=SbxHabitatConfig(image="sandbox@sha256:" + "a" * 64),
        user_id=owner.id,
        host_path=host,
    )
    remote.mounts["home"] = PurePosixPath("/volumes/profiles/sbx")
    (guest / "volumes/profiles/sbx").mkdir(parents=True)
    remote.mounts["attachments"] = PurePosixPath("/volumes/attachments")
    remote.rpc = AsyncMock(return_value=client)
    yield (
        Invocation(
            id=uuid7(),
            conversation=conversation,
            workspace=Workspace(storage, remote),
        ),
        attachments_path,
    )
    assert not descriptors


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


async def collect(
    files: FileManager, source: HabitatFileData, *, invocation: Invocation
) -> bytes:
    async with files.live(source, invocation.workspace) as attachment:
        return b"".join([chunk async for chunk in attachment.chunks])


@pytest.mark.parametrize("cancel", [False, True])
async def test_prefetch_overlaps_one_read_and_stops_when_consumer_leaves(
    cancel: bool,
) -> None:
    started = anyio.Event()
    stopped = anyio.Event()
    reads = 0

    async def read(size: int) -> bytes:
        nonlocal reads
        reads += 1
        if reads == 1:
            return b"first"
        started.set()
        try:
            await anyio.sleep_forever()
            pytest.fail("Read-ahead should be cancelled when the consumer leaves")
        finally:
            stopped.set()

    stream = Mock(spec=AsyncFileStream, read=read)
    with anyio.CancelScope() as scope:
        async with aclosing(prefetch(stream, expected_size=5)) as chunks:
            assert await anext(chunks) == b"first"
            with anyio.fail_after(2):
                await started.wait()
            assert reads == 2
            if cancel:
                scope.cancel()
                await checkpoint()
    assert stopped.is_set()


@pytest.mark.parametrize("size", [0, 1024 * 1024 + 17])
async def test_stream_round_trip(
    files: FileManager, destination: tuple[Invocation, Path], size: int
) -> None:
    invocation, attachments = destination
    data = os.urandom(size)
    stored = await files.write(
        UploadFile(BytesIO(data), filename="result.bin"), owner_id=invocation.owner_id
    )
    copy = await files.materialize(stored.id, invocation=invocation)
    assert (attachments / copy.relative_path).read_bytes() == data
    async with files.live(copy, invocation.workspace) as attachment:
        assert attachment.size == size
        parts = [chunk async for chunk in attachment.chunks]
    assert all(0 < len(part) <= 512 * 1024 for part in parts)
    assert b"".join(parts) == data


@pytest.mark.parametrize("live", [False, True])
async def test_dematerialize_stops_between_chunks(
    files: FileManager, destination: tuple[Invocation, Path], live: bool
) -> None:
    invocation, _ = destination
    owner_id = invocation.owner_id
    assert owner_id is not None
    stored = await files.write(
        UploadFile(BytesIO(bytes(1024 * 1024)), filename="result.bin"),
        owner_id=owner_id,
    )
    source = (
        await files.materialize(stored.id, invocation=invocation)
        if live
        else StoredFileData(file_id=stored.id)
    )
    async with files.dematerialize(
        source, owner_id=owner_id, invocation=invocation
    ) as upload:
        assert await anext(upload.chunks)
        await invocation.interruption.request()
        with pytest.raises(RunInterrupted):
            await anext(upload.chunks)
    assert not files.lock(stored.id).locked()


async def test_materialize_is_on_demand_and_retained_for_the_thread(
    files: FileManager,
    stored: FileVariant,
    destination: tuple[Invocation, Path],
    tmp_path: Path,
) -> None:
    invocation, attachments_path = destination
    data = await files.read(stored.id, owner_id=invocation.owner_id)
    assert list(attachments_path.iterdir()) == []
    materialized = await files.materialize(stored.id, invocation=invocation)
    assert materialized.relative_path.name == stored.name
    assert materialized.thread_id == invocation.thread_id
    assert invocation.workspace.storage.attachments is not None
    assert materialized.volume_id == invocation.workspace.storage.attachments.id
    assert materialized.file.media_type == "image/png"
    assert materialized.file.size == len(data)
    assert materialized.relative_path.parts[0] == str(invocation.thread_id)
    copy = attachments_path / materialized.relative_path
    assert copy.read_bytes() == data
    edited = b"agent edits the retained copy"
    copy.write_bytes(edited)
    assert await collect(files, materialized, invocation=invocation) == edited
    assert copy.read_bytes() == edited
    storage = tmp_path / "stored"
    assert [p for p in storage.rglob("*") if p.is_file()] == [storage / stored.key]
    assert await files.read(stored.id, owner_id=invocation.owner_id) == data
    assert not invocation.workspace.storage.volume.path.exists()
    assert invocation.workspace.storage.attachments is not None
    assert not invocation.workspace.storage.attachments.path.exists()


async def test_legacy_filename_remains_readable_but_cannot_be_materialized(
    files: FileManager,
    stored: FileVariant,
    destination: tuple[Invocation, Path],
) -> None:
    invocation, attachments = destination
    async with async_session() as session:
        row = await session.one(File, expressions=[File["id"] == stored.id])
        row.name = "old\nname.png"
        await session.commit()

    assert await files.read(stored.id, owner_id=invocation.owner_id) == (
        bytes(range(256)) * 1024
    )
    with pytest.raises(ValueError, match="control characters"):
        await files.materialize(stored.id, invocation=invocation)
    assert not list(attachments.iterdir())


async def test_dematerialize_streams_the_selected_version(
    files: FileManager, destination: tuple[Invocation, Path], tmp_path: Path
) -> None:
    invocation, attachments = destination
    owner_id = invocation.owner_id
    assert owner_id is not None
    data = os.urandom(1024 * 1024 + 17)
    stored = await files.write(
        UploadFile(
            BytesIO(data),
            filename="result.png",
            headers=Headers({"content-type": "application/octet-stream"}),
        ),
        owner_id=owner_id,
    )
    original = StoredFileData(file_id=stored.id)
    live = await files.materialize(stored.id, invocation=invocation)
    (attachments / live.relative_path).write_bytes(b"edited")

    async with files.dematerialize(original, owner_id=owner_id) as upload:
        assert upload.name == "result.png"
        assert upload.media_type == "application/octet-stream"
        assert upload.size == len(data)
        parts = [part async for part in upload.chunks]
        assert len(parts) > 1
        assert b"".join(parts) == data

    async with files.dematerialize(
        live, owner_id=owner_id, invocation=invocation
    ) as upload:
        assert upload.name == "result.png"
        assert upload.media_type == "image/png"
        assert upload.size == len(b"edited")
        assert b"".join([part async for part in upload.chunks]) == b"edited"
    storage = tmp_path / "stored"
    assert [p for p in storage.rglob("*") if p.is_file()] == [storage / stored.key]


@pytest.mark.parametrize("size_delta", [-1, 1])
async def test_live_attachment_rejects_length_changes_after_open(
    files: FileManager,
    stored: FileVariant,
    destination: tuple[Invocation, Path],
    size_delta: int,
) -> None:
    invocation, attachments = destination
    assert invocation.owner_id is not None
    live = await files.materialize(stored.id, invocation=invocation)
    async with files.dematerialize(
        live, owner_id=invocation.owner_id, invocation=invocation
    ) as upload:
        (attachments / live.relative_path).write_bytes(bytes(upload.size + size_delta))
        with pytest.raises(ValueError, match="differs from file metadata"):
            _ = [chunk async for chunk in upload.chunks]


async def test_dematerialize_requires_the_source_owner_and_live_invocation(
    files: FileManager, stored: FileVariant, destination: tuple[Invocation, Path]
) -> None:
    invocation, attachments = destination
    owner_id = invocation.owner_id
    assert owner_id is not None
    live = await files.materialize(stored.id, invocation=invocation)
    with pytest.raises(HabitatError, match="Workspace access is unavailable"):
        async with files.open_attachment(live, owner_id=owner_id):
            pytest.fail("A standalone file manager cannot reopen a workspace")
    with pytest.raises(PermissionError):
        async with files.dematerialize(live, owner_id=owner_id):
            pytest.fail("A live file needs an invocation")
    with pytest.raises(PermissionError):
        async with files.dematerialize(live, owner_id=uuid7(), invocation=invocation):
            pytest.fail("A different owner cannot borrow the source invocation")
    with pytest.raises(FileNotFoundError):
        async with files.dematerialize(
            StoredFileData(file_id=stored.id), owner_id=uuid7()
        ):
            pytest.fail("A different owner cannot read the stored file")
    (attachments / live.relative_path).unlink()
    with pytest.raises(FileNotFoundError):
        async with files.dematerialize(live, owner_id=owner_id, invocation=invocation):
            pytest.fail("A missing live file must not deliver the original")


async def test_abandoned_upload_closes_the_stream_without_locking_the_file(
    files: FileManager, stored: FileVariant
) -> None:
    assert stored.owner_id is not None
    source = StoredFileData(file_id=stored.id)
    async with files.dematerialize(source, owner_id=stored.owner_id) as upload:
        assert not files.lock(stored.id).locked()
        assert await anext(upload.chunks)
    assert not files.lock(stored.id).locked()
    assert await anext(upload.chunks, None) is None


@pytest.mark.parametrize("size_delta", [-1, 1])
async def test_attachment_rejects_a_changed_stream_after_the_size_check(
    files: FileManager, stored: FileVariant, size_delta: int
) -> None:
    assert stored.owner_id is not None
    reader = AsyncMock()
    reader.read.side_effect = [bytes(stored.size + size_delta), b""]
    storage = Mock(wraps=files.storage)
    storage.layer = Mock(return_value=storage)
    storage.open = AsyncMock(return_value=reader)
    manager = FileManager(storage=storage)
    source = StoredFileData(file_id=stored.id)
    async with manager.dematerialize(source, owner_id=stored.owner_id) as upload:
        with pytest.raises(ValueError, match="differs from file metadata"):
            _ = [chunk async for chunk in upload.chunks]
    reader.close.assert_awaited_once()
    assert not manager.lock(stored.id).locked()


async def test_outbound_ledger_keeps_only_the_source_reference_for_a_materialized_file(
    files: FileManager, stored: FileVariant, destination: tuple[Invocation, Path]
) -> None:
    invocation, _ = destination
    copy = await files.materialize(stored.id, invocation=invocation)
    manager = a_thread_manager(users=UserManager(), nerve=Nerve(), files=files)
    message = await manager.record_outbound(
        ThreadKey(channel_tentacle_id="test", chat_type="dm", chat_id="other"),
        agent_tentacle_id="inkling",
        segments=[FileSegment(data=copy)],
        sender=UserProfile(channel_user_id="bot", name="Bot"),
        owner_id=invocation.owner_id,
    )
    async with async_session() as session:
        restored = await session.get(ThreadMessage, message.id)
    assert restored is not None
    assert restored.thread_id != invocation.thread_id
    assert restored.segments == [
        FileSegment(
            data=HabitatFileData(
                thread_id=invocation.thread_id,
                volume_id=copy.volume_id,
                relative_path=copy.relative_path,
            )
        )
    ]
    files.config.max_files_per_message = 1
    assert not files.too_many_attachments([FileSegment(data=copy), *restored.segments])


def test_standalone_workspace_mounts_project_but_cannot_publish_files(
    tmp_path: Path,
) -> None:
    owner_id = uuid7()
    volume = Volume(owner_id=owner_id, storage=HostDirectory(tmp_path))
    project = Project(owner_id=owner_id, volume_id=volume.id, name="project")
    workspace = Workspace(
        WorkspaceVolumes(thread_id=None, volume=volume, project=project),
        NativeHabitat(mode="native"),
    )
    assert workspace.mounts[volume.id].root == tmp_path
    with pytest.raises(PermissionError, match="owning thread"):
        workspace.reference("report.pdf")


def test_workspace_reference_requires_a_unique_innermost_mount(tmp_path: Path) -> None:
    owner_id = uuid7()
    thread_id = uuid7()
    primary = Volume(owner_id=owner_id, storage=HostDirectory(tmp_path))
    nested = Volume(owner_id=owner_id, storage=HostDirectory(tmp_path / "nested"))
    storage = WorkspaceVolumes(
        thread_id=thread_id, volume=primary, additional_volumes=[nested]
    )
    habitat = NativeHabitat(mode="native")
    workspace = Workspace(storage, habitat)
    source = workspace.reference("nested/report.pdf")
    assert source.volume_id == nested.id
    assert source.relative_path == PurePosixPath("report.pdf")

    habitat.mounts["working"][nested.id] = PurePosixPath(tmp_path)
    with pytest.raises(PermissionError, match="multiple volumes"):
        Workspace(storage, habitat).reference("report.pdf")


def test_file_mounts_are_reused_only_within_the_invocation(tmp_path: Path) -> None:
    thread_id = uuid7()
    volume = Volume(owner_id=uuid7(), storage=HostDirectory(tmp_path))
    storage = WorkspaceVolumes(thread_id=thread_id, volume=volume)
    habitat = NativeHabitat(mode="native")
    invocation = Invocation(
        id=uuid7(),
        conversation=Conversation(thread_id=thread_id, agent_tentacle_id="test"),
        workspace=Workspace(storage, habitat),
    )
    mounted = invocation.workspace
    assert mounted.mounts is invocation.workspace.mounts
    assert mounted.mounts[volume.id] is mounted.mounts_by_root[PurePosixPath(tmp_path)]
    source = mounted.reference("file")
    other = NativeHabitat(mode="native")
    other.mounts["working"][volume.id] = PurePosixPath("/other")
    second = replace(
        invocation,
        id=uuid7(),
        workspace=Workspace(storage, other),
    )
    assert second.workspace.reference("/other/file") == source
    assert mounted.reference(str(tmp_path / "file")) == source
    assert invocation.habitat is habitat
    assert second.habitat is other
    with pytest.raises(PermissionError, match="outside"):
        second.workspace.reference(str(tmp_path / "file"))


@pytest.mark.parametrize("additional", [False, True])
async def test_live_reads_only_the_selected_checkout(
    files: FileManager, destination: tuple[Invocation, Path], additional: bool
) -> None:
    invocation, attachments = destination
    primary = invocation.volume
    other = Volume(
        owner_id=invocation.owner_id,
        storage=HostDirectory(primary.path.parent / "other"),
    )
    workspace = replace(
        invocation.workspace,
        storage=replace(
            invocation.workspace.storage, additional_volumes=[other], worktree=True
        ),
    )
    invocation = replace(invocation, workspace=workspace)
    volume = other if additional else primary
    project = attachments.parent / volume.path.name
    if isinstance(invocation.habitat, NativeHabitat):
        invocation.habitat.mounts["working"][volume.id] = PurePosixPath(project)
    checkout = project / workspace.storage.directory
    checkout.mkdir(parents=True)
    (checkout / "result.bin").write_bytes(b"\x00\xff")
    (project / "result.bin").write_bytes(b"outside checkout")
    source = HabitatFileData(
        thread_id=invocation.thread_id,
        volume_id=volume.id,
        relative_path=PurePosixPath(workspace.storage.directory) / "result.bin",
    )
    path = invocation.habitat.path(volume) / source.relative_path
    assert await files.reference(str(path), invocation=invocation) == source
    reported = FileSegment(data=FileData(file=str(path)))
    assert await files.reply_file(reported, invocation) == FileSegment(data=source)
    assert await collect(files, source, invocation=invocation) == b"\x00\xff"
    with pytest.raises(PermissionError):
        await collect(
            files,
            replace(source, relative_path=PurePosixPath("result.bin")),
            invocation=invocation,
        )


async def test_reply_preserves_only_owned_stored_files(
    files: FileManager, stored: FileVariant, destination: tuple[Invocation, Path]
) -> None:
    invocation, _ = destination
    segment = FileSegment(data=StoredFileData(file_id=stored.id))
    assert await files.reply_file(segment, invocation) is segment
    unavailable = TextSegment(data={"text": "[file unavailable]"})
    assert await files.reply_file(segment, None) == unavailable
    missing = FileSegment(data=StoredFileData(file_id=uuid7()))
    assert await files.reply_file(missing, invocation) == unavailable


async def test_reply_file_resolution_preserves_interruption(
    files: FileManager, destination: tuple[Invocation, Path]
) -> None:
    invocation, _ = destination
    await invocation.interruption.request()
    reply = AgentRunResultEvent(
        AgentRunResult([FileSegment(data=FileData(file="result.txt"))])
    )
    with pytest.raises(RunInterrupted):
        await files.resolve_reply_files(reply, invocation)


async def test_invocation_cannot_claim_another_threads_workspace(
    destination: tuple[Invocation, Path],
) -> None:
    invocation, _ = destination
    other = replace(
        invocation.workspace,
        storage=replace(invocation.workspace.storage, thread_id=uuid7()),
    )
    with pytest.raises(PermissionError, match="owning thread"):
        replace(invocation, workspace=other)


async def test_live_rejects_foreign_references_and_attachment_escapes(
    files: FileManager, stored: FileVariant, destination: tuple[Invocation, Path]
) -> None:
    invocation, attachments = destination
    copy = await files.materialize(stored.id, invocation=invocation)
    sibling = uuid7()
    private = PurePosixPath(str(sibling)) / "private"
    (attachments / private).parent.mkdir()
    (attachments / private).write_bytes(b"other thread")
    for source in (
        replace(copy, thread_id=sibling),
        replace(copy, volume_id=uuid7()),
        replace(copy, relative_path=private),
    ):
        with pytest.raises(PermissionError):
            await collect(files, source, invocation=invocation)

    if isinstance(invocation.habitat, SbxHabitat):
        foreign = replace(invocation.habitat, user_id=uuid7())
        with pytest.raises(PermissionError, match="owners do not match"):
            replace(invocation.workspace, habitat=foreign)

    path = attachments / copy.relative_path
    path.unlink()
    path.symlink_to(attachments / private)
    with pytest.raises(PermissionError, match="resolves outside"):
        await collect(files, copy, invocation=invocation)


async def test_live_does_not_fall_back_to_the_stored_original(
    files: FileManager, stored: FileVariant, destination: tuple[Invocation, Path]
) -> None:
    invocation, attachments = destination
    copy = await files.materialize(stored.id, invocation=invocation)
    (attachments / copy.relative_path).unlink()
    with pytest.raises(FileNotFoundError):
        await collect(files, copy, invocation=invocation)


async def test_dematerialize_checks_interruption_before_reading(
    files: FileManager, destination: tuple[Invocation, Path]
) -> None:
    invocation, _ = destination
    assert invocation.owner_id is not None
    source = HabitatFileData(
        thread_id=invocation.thread_id,
        volume_id=invocation.volume.id,
        relative_path=PurePosixPath("missing"),
    )
    await invocation.interruption.request()
    with pytest.raises(RunInterrupted):
        async with files.dematerialize(
            source, owner_id=invocation.owner_id, invocation=invocation
        ):
            pytest.fail("An interrupted run must not open a file")


async def test_habitat_mkdir_reuses_only_directories_when_requested(
    destination: tuple[Invocation, Path],
) -> None:
    invocation, attachments = destination
    habitat = invocation.habitat
    directory = invocation.attachments
    assert directory is not None
    await habitat.mkdir(directory)
    with pytest.raises(FileExistsError):
        await habitat.mkdir(directory)
    await habitat.mkdir(directory, exist_ok=True)

    (attachments / "file").write_bytes(b"existing")
    (attachments / "link").symlink_to(directory.name, target_is_directory=True)
    for name in ("file", "link"):
        with pytest.raises(FileExistsError):
            await habitat.mkdir(directory.parent / name, exist_ok=True)
    with pytest.raises(FileNotFoundError):
        await habitat.mkdir(directory / "missing" / "child", exist_ok=True)


async def test_shared_filesystem_keeps_workspace_roots_independent(
    destination: tuple[Invocation, Path],
) -> None:
    invocation, attachments = destination
    habitat = invocation.habitat
    shared = habitat.filesystem
    assert invocation.attachments is not None
    sibling_id = uuid7()
    sibling = replace(
        invocation,
        conversation=Conversation(thread_id=sibling_id, agent_tentacle_id="test"),
        workspace=replace(
            invocation.workspace,
            storage=replace(invocation.workspace.storage, thread_id=sibling_id),
        ),
    )
    assert sibling.attachments is not None
    for thread in (invocation.attachments, sibling.attachments):
        (attachments / thread.name).mkdir()
        workspace = habitat.workspace_backend(str(thread))
        assert await workspace.working_dir() == str(thread)
        with pytest.raises(ValueError, match="workspace root"):
            await workspace.remove(str(thread))
    assert sibling.habitat.filesystem is shared


async def test_repeated_materialization_does_not_overwrite_an_earlier_copy(
    files: FileManager, stored: FileVariant, destination: tuple[Invocation, Path]
) -> None:
    invocation, attachments_path = destination
    first = await files.materialize(stored.id, invocation=invocation)
    original = attachments_path / first.relative_path
    original.write_bytes(b"retained changes")
    second = await files.materialize(stored.id, invocation=invocation)
    assert first.relative_path != second.relative_path
    assert original.read_bytes() == b"retained changes"
    assert (attachments_path / second.relative_path).read_bytes() == await files.read(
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
    invocations = an_invocation_manager(
        FakeUserManager(), a_workspace_manager(root=tmp_path / "volumes")
    )
    stored = await files.write(
        UploadFile(BytesIO(b"retained attachment"), filename="notes.txt"),
        owner_id=thread.owner_id,
    )
    async with invocations.invoke(
        FakeAgent(id=conversation.agent_tentacle_id),
        preferences={"habitat": HabitatPreferences(name="native", mode="native")},
        owner_id=thread.owner_id,
        thread=thread,
        conversation=conversation,
    ) as first:
        materialized = await files.materialize(stored.id, invocation=first)
        assert first.workspace.storage.attachments is not None
        path = (
            first.habitat.path(first.workspace.storage.attachments)
            / materialized.relative_path
        )
    assert await anyio.Path(path).read_bytes() == b"retained attachment"
    async with invocations.invoke(
        FakeAgent(id=conversation.agent_tentacle_id),
        preferences={"habitat": HabitatPreferences(name="native", mode="native")},
        owner_id=thread.owner_id,
        thread=thread,
        conversation=conversation,
    ) as second:
        assert second.id != first.id
        assert second.thread_id == materialized.thread_id
        assert second.workspace.storage.attachments is not None
        assert second.workspace.storage.attachments.id == materialized.volume_id
        assert (
            second.habitat.path(second.workspace.storage.attachments)
            / materialized.relative_path
            == path
        )
        assert await anyio.Path(path).read_bytes() == b"retained attachment"
        assert (
            await collect(files, materialized, invocation=second)
            == b"retained attachment"
        )
    assert await anyio.Path(path).exists()
    assert (
        await files.read(stored.id, owner_id=thread.owner_id) == b"retained attachment"
    )


async def test_missing_or_foreign_file_never_creates_a_copy(
    files: FileManager, destination: tuple[Invocation, Path]
) -> None:
    invocation, attachments_path = destination
    other = await a_user("other")
    foreign = await files.write(
        UploadFile(BytesIO(b"private"), filename="secret.txt"), owner_id=other.id
    )
    for file_id in (uuid7(), foreign.id):
        with pytest.raises(FileNotFoundError):
            await files.materialize(file_id, invocation=invocation)
    assert list(attachments_path.iterdir()) == []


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
    invocation, attachments_path = destination
    thread_directory = attachments_path / str(invocation.thread_id)

    async def fail(data: bytes) -> None:
        (next(thread_directory.iterdir()) / stored.name).write_bytes(data[:17])
        raise OSError("transfer failed")

    writer = (
        anyio.AsyncFile
        if isinstance(invocation.habitat, NativeHabitat)
        else RehFileStream
    )
    monkeypatch.setattr(writer, "write", AsyncMock(side_effect=fail))
    with pytest.raises(OSError, match="transfer failed"):
        await files.materialize(stored.id, invocation=invocation)
    assert list(thread_directory.iterdir()) == []


async def test_materialize_cleans_up_when_interrupted_during_write(
    files: FileManager,
    stored: FileVariant,
    destination: tuple[Invocation, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invocation, attachments_path = destination

    async def interrupt(data: bytes) -> int:
        await invocation.interruption.request()
        return len(data)

    writer = (
        anyio.AsyncFile
        if isinstance(invocation.habitat, NativeHabitat)
        else RehFileStream
    )
    monkeypatch.setattr(writer, "write", AsyncMock(side_effect=interrupt))
    with pytest.raises(RunInterrupted):
        await files.materialize(stored.id, invocation=invocation)
    assert not files.lock(stored.id).locked()
    assert list((attachments_path / str(invocation.thread_id)).iterdir()) == []


async def test_transfer_cancellation_shields_cleanup(
    files: FileManager,
    stored: FileVariant,
    destination: tuple[Invocation, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invocation, attachments_path = destination

    async def cancel(data: bytes) -> None:
        scope.cancel()
        await checkpoint()

    writer = (
        anyio.AsyncFile
        if isinstance(invocation.habitat, NativeHabitat)
        else RehFileStream
    )
    monkeypatch.setattr(writer, "write", AsyncMock(side_effect=cancel))
    with anyio.CancelScope() as scope:
        await files.materialize(stored.id, invocation=invocation)
        pytest.fail("A canceled transfer must not return a handle")
    assert list((attachments_path / str(invocation.thread_id)).iterdir()) == []


async def test_preexisting_symlink_is_not_followed_or_removed(
    files: FileManager,
    stored: FileVariant,
    destination: tuple[Invocation, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    invocation, attachments_path = destination
    allocation_id = uuid7()
    monkeypatch.setattr("octomate.managers.files.uuid7", lambda: allocation_id)
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / stored.name
    sentinel.write_bytes(b"unrelated file")
    directory = attachments_path / str(invocation.thread_id) / str(allocation_id)
    directory.parent.mkdir(parents=True)
    directory.symlink_to(outside, target_is_directory=True)

    with pytest.raises(FileExistsError):
        await files.materialize(stored.id, invocation=invocation)
    assert directory.is_symlink()
    assert sentinel.read_bytes() == b"unrelated file"


async def test_allocation_collision_preserves_the_retained_copy(
    files: FileManager,
    stored: FileVariant,
    destination: tuple[Invocation, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invocation, attachments = destination
    allocation_id = uuid7()
    monkeypatch.setattr("octomate.managers.files.uuid7", lambda: allocation_id)
    first = await files.materialize(stored.id, invocation=invocation)
    retained = attachments / first.relative_path
    retained.write_bytes(b"retained edits")

    with pytest.raises(FileExistsError):
        await files.materialize(stored.id, invocation=invocation)
    assert retained.read_bytes() == b"retained edits"


async def test_corrupt_stored_content_never_creates_a_copy(
    files: FileManager, stored: FileVariant, destination: tuple[Invocation, Path]
) -> None:
    invocation, attachments_path = destination
    await files.storage.write(stored.key, b"truncated")
    with pytest.raises(ValueError, match="differs from file metadata"):
        await files.materialize(stored.id, invocation=invocation)
    assert list(attachments_path.iterdir()) == []


async def test_thread_directory_cannot_redirect_outside_the_allocation(
    files: FileManager, stored: FileVariant, destination: tuple[Invocation, Path]
) -> None:
    invocation, attachments_path = destination
    outside = attachments_path.parent / "outside"
    outside.mkdir()
    directory = attachments_path / str(invocation.thread_id)
    directory.symlink_to(outside, target_is_directory=True)

    with pytest.raises(PermissionError, match="outside its allocation"):
        await files.materialize(stored.id, invocation=invocation)
    assert directory.is_symlink()
    assert list(outside.iterdir()) == []


async def test_without_attachments_fails_before_materialization(
    files: FileManager, stored: FileVariant, destination: tuple[Invocation, Path]
) -> None:
    invocation, attachments_path = destination
    invocation = replace(
        invocation,
        workspace=replace(
            invocation.workspace,
            storage=replace(invocation.workspace.storage, attachments=None),
        ),
    )
    with pytest.raises(ValueError, match="owned attachments volume"):
        await files.materialize(stored.id, invocation=invocation)
    assert list(attachments_path.iterdir()) == []
