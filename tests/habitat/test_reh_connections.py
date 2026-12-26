"""Shared RPC ownership, disconnects, and concurrent acquisition."""

import asyncio
from collections.abc import AsyncGenerator
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock

import anyio
import pytest
from anyio.abc import ByteStream
from pydantic import SecretStr
from uuid_utils.compat import uuid7
from websockets.asyncio.client import ClientConnection
from websockets.protocol import State

from octomate.config.habitat import SbxHabitatConfig, SrtHabitatConfig
from octomate.habitat.base import Habitat, HabitatError, ManagedHabitat
from octomate.habitat.native import NativeHabitat
from octomate.habitat.reh.client import RehClient, RehError
from octomate.habitat.reh.filesystem import RemoteFileSystem
from octomate.habitat.reh.workspace import RehWorkspaceBackend
from octomate.habitat.sbx import SbxHabitat
from octomate.habitat.srt import SrtHabitat
from tests.habitat.test_contracts import IMAGE


@pytest.fixture(params=["native", "srt", "sbx"])
async def habitat(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[Habitat]:
    stopped = asyncio.Event()

    async def run(owner: Habitat, ready: asyncio.Future[str | Path]) -> None:
        stopped.clear()
        stream = AsyncMock(spec=ByteStream)
        stream.send_eof.side_effect = stopped.set
        owner.reh.stream = stream
        ready.set_result("ws://localhost:1234")
        await stopped.wait()

    monkeypatch.setattr(Habitat, "run_reh", run)
    owner: Habitat
    match request.param:
        case "native":
            owner = NativeHabitat(mode="native", host_path=tmp_path)
        case "srt":
            owner = SrtHabitat(
                mode="workspace",
                config=SrtHabitatConfig(reh_dir=Path("/runtime")),
                user_id=uuid7(),
                host_path=tmp_path,
            )
        case _:
            owner = SbxHabitat(
                mode="hosted",
                config=SbxHabitatConfig(image=IMAGE),
                user_id=uuid7(),
                host_path=tmp_path,
            )
    monkeypatch.setattr(owner, "start_runtime", AsyncMock())
    try:
        yield owner
    finally:
        await owner.stop_reh()


@pytest.fixture
async def clients() -> AsyncGenerator[list[RehClient]]:
    clients: list[RehClient] = []
    for _ in range(2):
        closed = asyncio.Event()
        socket = AsyncMock(spec=ClientConnection)
        socket.state = State.OPEN
        socket.recv.side_effect = closed.wait
        socket.close.side_effect = closed.set
        client = RehClient(socket, max_message_bytes=1024)
        client.reader = asyncio.create_task(client.read_messages())
        clients.append(client)
    try:
        yield clients
    finally:
        await asyncio.gather(*(client.close() for client in clients))


async def test_concurrent_borrowers_share_one_connection(
    habitat: Habitat, clients: list[RehClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    opening = AsyncMock()

    async def open_client(
        endpoint: str | Path, token: SecretStr, *, max_message_bytes: int
    ) -> RehClient:
        started.set()
        await release.wait()
        await opening(endpoint, token, max_message_bytes=max_message_bytes)
        return clients[0]

    monkeypatch.setattr(RehClient, "open", open_client)
    first = asyncio.create_task(habitat.rpc())
    await started.wait()
    cancelled = asyncio.create_task(habitat.rpc())
    others = [asyncio.create_task(habitat.rpc()) for _ in range(8)]
    cancelled.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert all(client is clients[0] for client in await asyncio.gather(first, *others))
    assert await habitat.rpc() is clients[0]
    opening.assert_awaited_once()
    assert clients[0].connected


@pytest.mark.parametrize("cancel", [False, True])
async def test_failed_acquisition_allows_the_next_caller_to_connect(
    habitat: Habitat,
    clients: list[RehClient],
    monkeypatch: pytest.MonkeyPatch,
    cancel: bool,
) -> None:
    opening = AsyncMock(side_effect=asyncio.CancelledError if cancel else OSError)
    monkeypatch.setattr(RehClient, "open", opening)
    with pytest.raises(asyncio.CancelledError if cancel else OSError):
        await habitat.rpc()
    opening.assert_awaited_once()
    assert habitat.reh.client is None
    opening.side_effect = None
    opening.return_value = clients[0]
    assert await habitat.rpc() is clients[0]
    assert opening.await_count == 2


async def test_disconnect_fails_active_calls_and_subscriptions_without_replay(
    habitat: Habitat, clients: list[RehClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    opening = AsyncMock(side_effect=clients)
    monkeypatch.setattr(RehClient, "open", opening)
    client = await habitat.rpc()
    async with client.listen("test", "events") as events:
        sent = asyncio.Event()
        monkeypatch.setattr(
            client.socket, "send", AsyncMock(side_effect=lambda _: sent.set())
        )
        pending = asyncio.create_task(client.call("test", "write", b"once"))
        event = asyncio.ensure_future(anext(events))
        await sent.wait()
        await client.close()
        with pytest.raises(RehError):
            await pending
        with pytest.raises(RehError):
            await event
    assert not client.connected
    acquired = await asyncio.gather(*(habitat.rpc() for _ in range(8)))
    assert all(client is clients[1] for client in acquired)
    assert opening.await_count == 2
    assert clients[1].pending == {}
    assert clients[1].listeners == {}


async def test_shutdown_closes_the_connection_and_rejects_acquisition(
    habitat: Habitat, clients: list[RehClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    opening = AsyncMock(return_value=clients[0])
    monkeypatch.setattr(RehClient, "open", opening)
    client = await habitat.rpc()
    await habitat.stop_reh()
    assert not client.connected
    assert habitat.reh.client is None
    assert habitat.reh.task is None
    assert habitat.reh.ready is None
    with pytest.raises(HabitatError, match="closed"):
        await habitat.rpc()
    opening.assert_awaited_once()
    opening.return_value = clients[1]
    await habitat.start()
    assert await habitat.rpc() is clients[1]
    assert opening.await_count == 2


@pytest.mark.parametrize("cancel", [False, True])
async def test_shutdown_during_acquisition_releases_the_new_connection(
    habitat: Habitat,
    clients: list[RehClient],
    monkeypatch: pytest.MonkeyPatch,
    cancel: bool,
) -> None:
    started, release = asyncio.Event(), asyncio.Event()

    async def open_client(
        _endpoint: str | Path, _token: SecretStr, *, max_message_bytes: int
    ) -> RehClient:
        started.set()
        await release.wait()
        return clients[0]

    monkeypatch.setattr(RehClient, "open", open_client)
    connecting = asyncio.create_task(habitat.rpc())
    await started.wait()

    async def stop() -> None:
        with anyio.CancelScope() as scope:
            if cancel:
                scope.cancel()
            await habitat.stop_reh()

    closing = asyncio.create_task(stop())
    await asyncio.sleep(0)
    assert not closing.done()
    queued = asyncio.create_task(habitat.rpc())
    release.set()
    assert await connecting is clients[0]
    await closing
    with pytest.raises(HabitatError, match="closed"):
        await queued
    assert not clients[0].connected
    assert habitat.reh.client is None


async def test_shutdown_cancels_startup_after_its_caller_was_cancelled(
    habitat: Habitat, monkeypatch: pytest.MonkeyPatch
) -> None:
    starting, stopped = asyncio.Event(), asyncio.Event()

    async def run(_owner: Habitat, ready: asyncio.Future[str | Path]) -> None:
        starting.set()
        try:
            await asyncio.Event().wait()
        finally:
            ready.cancel()
            stopped.set()

    monkeypatch.setattr(Habitat, "run_reh", run)
    acquiring = asyncio.create_task(habitat.rpc())
    await starting.wait()
    acquiring.cancel()
    with pytest.raises(asyncio.CancelledError):
        await acquiring
    async with asyncio.timeout(1):
        await habitat.stop_reh()
    assert stopped.is_set()
    assert habitat.reh.closed
    assert habitat.reh.task is None
    assert habitat.reh.ready is None


async def test_exited_server_does_not_reuse_or_reconnect(
    habitat: Habitat, clients: list[RehClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    opening = AsyncMock(return_value=clients[0])
    monkeypatch.setattr(RehClient, "open", opening)
    await habitat.rpc()
    assert habitat.reh.stream is not None
    await habitat.reh.stream.send_eof()
    assert habitat.reh.task is not None
    await habitat.reh.task
    with pytest.raises(HabitatError, match="exited"):
        await habitat.rpc()
    opening.assert_awaited_once()


async def check_shared_rpc(habitat: ManagedHabitat, root: PurePosixPath) -> RehClient:
    client = await habitat.rpc()
    assert habitat.reh.client is client
    node = str(habitat.reh_directory / "node")
    await RemoteFileSystem(client).mkdir(str(root))
    files = RehWorkspaceBackend(habitat, str(root))
    started = asyncio.Event()

    async def idle_process() -> None:
        async with habitat.resident(
            node, "-e", "process.stdin.resume()", workdir=str(root)
        ):
            started.set()
            await asyncio.Event().wait()

    async def echo(index: int) -> None:
        payload = bytes([index]) * 32768
        path = str(root / str(index))
        async with habitat.resident(
            node, "-e", "process.stdin.pipe(process.stdout)", workdir=str(root)
        ) as stream:
            await files.write_bytes(path, payload)
            assert await habitat.rpc() is client
            await stream.send(payload)
            await stream.send_eof()
            received = bytearray()
            async for chunk in stream:
                received.extend(chunk)
            assert received == payload
            assert await files.read_bytes(path) == payload

    idle = asyncio.create_task(idle_process())
    try:
        await asyncio.wait_for(started.wait(), 15)
        await asyncio.gather(*(echo(index) for index in range(3)))
    finally:
        idle.cancel()
        with pytest.raises(asyncio.CancelledError):
            await idle
    assert await habitat.rpc() is client
    assert client.connected
    assert await files.read_bytes(str(root / "1")) == bytes([1]) * 32768
    pid = (await client.environment()).pid
    results = await asyncio.gather(
        *(
            habitat.run([node, "-e", f"console.log({index})"], workdir=str(root))
            for index in range(3)
        )
    )
    assert [result.stdout.strip() for result in results] == ["0", "1", "2"]
    await client.socket.close()
    fresh = await habitat.rpc()
    assert fresh is not client
    assert (await fresh.environment()).pid == pid
    await habitat.stop()
    assert not fresh.connected
    with pytest.raises(HabitatError, match="closed"):
        await habitat.rpc()
    await habitat.start()
    restarted = await habitat.rpc()
    assert restarted is not fresh
    assert (await restarted.environment()).pid != pid
    return restarted
