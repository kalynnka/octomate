"""Protocol fixtures and confinement boundaries for the additive REH bridge."""

import asyncio
import json
import shutil
import struct
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock, Mock

import anyio
import pytest
from anyio.abc import ByteStream
from anyio.streams.buffered import BufferedByteReceiveStream
from pydantic import JsonValue, ValidationError
from uuid_utils.compat import uuid7
from websockets.asyncio.client import ClientConnection

from octomate.config.habitat import SrtHabitatConfig
from octomate.habitat import HabitatError
from octomate.habitat.base import ManagedHabitat, RehPaths
from octomate.habitat.reh.client import (
    RehClient,
    RehError,
    RehFailure,
    decode,
    encode,
)
from octomate.habitat.srt import SrtHabitat
from tests.habitat.test_srt import habitat as habitat


@pytest.mark.parametrize(
    ("wire", "value"),
    [
        (b"\x00", None),
        (b"\x01\x02hi", "hi"),
        (b"\x06\xc9\x01", 201),
        (b"\x06\xff\xff\xff\xff\x0f", -1),
        (b'\x05\x08{"id":7}', {"id": 7}),
        (b"\x04\x02\x06\xc9\x01\x06\x07", [201, 7]),
    ],
)
def test_upstream_ipc_value_fixtures(wire: bytes, value: JsonValue) -> None:
    assert decode(wire) == (value, len(wire))


@pytest.mark.parametrize(
    "wire", [b"", b"\x01\x04hi", b"\x06\x80", b"\x01" + b"\x80" * 5]
)
def test_truncated_or_overlong_values_fail(wire: bytes) -> None:
    with pytest.raises(RehError):
        decode(wire)


async def test_fragmented_protocol_frames_and_acknowledgements() -> None:
    payload = b'\x04\x02\x06\xc9\x01\x06\x07\x05\x08{"id":7}'
    ack = struct.pack(">BIII", 3, 0, 1, 0)
    message = struct.pack(">BIII", 1, 9, 1, len(payload)) + payload
    socket = AsyncMock(spec=ClientConnection)
    socket.recv.side_effect = [ack + message[:5], message[5:15], message[15:]]
    client = RehClient(socket, max_message_bytes=1024)

    assert await client.message() == ([201, 7], {"id": 7})
    socket.send.assert_awaited_once_with(struct.pack(">BIII", 3, 0, 9, 0))


@pytest.mark.parametrize("limit", [1024, 32 * 1024 * 1024])
async def test_oversized_protocol_frame_fails_before_reading_payload(
    limit: int,
) -> None:
    socket = AsyncMock(spec=ClientConnection)
    socket.recv.return_value = struct.pack(">BIII", 1, 1, 0, limit + 1)
    with pytest.raises(RehError, match="message limit"):
        await RehClient(socket, max_message_bytes=limit).receive()
    socket.recv.assert_awaited_once()


@pytest.mark.parametrize("limit", [0, -1, True, "1024", 1.5])
def test_habitat_rpc_limit_requires_a_positive_integer(limit: JsonValue) -> None:
    with pytest.raises(ValidationError, match="rpc_max_message_bytes"):
        SrtHabitatConfig.model_validate({"rpc_max_message_bytes": limit})


@pytest.mark.parametrize("endpoint", ["ws://localhost:1234", Path("/tmp/reh.sock")])
async def test_connection_uses_habitat_rpc_limit(
    endpoint: str | Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stopped = asyncio.Event()

    async def run(owner: ManagedHabitat, ready: asyncio.Future[str | Path]) -> None:
        ready.set_result(endpoint)
        await stopped.wait()

    monkeypatch.setattr(ManagedHabitat, "run_reh", run)
    socket = AsyncMock(spec=ClientConnection)
    payloads = [
        (2, b'{"type":"sign"}'),
        (2, b'{"type":"ok"}'),
        (1, b"\x04\x01\x06\xc8\x01\x00"),
    ]
    socket.recv.side_effect = [
        struct.pack(">BIII", kind, 1, 0, len(payload)) + payload
        for kind, payload in payloads
    ]
    connection = AsyncMock(return_value=socket)
    monkeypatch.setattr("octomate.habitat.reh.client.connect", connection)
    monkeypatch.setattr("octomate.habitat.reh.client.unix_connect", connection)
    owner = SrtHabitat(
        mode="workspace",
        config=SrtHabitatConfig(rpc_max_message_bytes=4096),
        user_id=uuid7(),
        host_path=Path("/work"),
    )
    try:
        client = await owner.rpc()
        assert client.max_message_bytes == 4096
        assert connection.call_args.kwargs["max_size"] == 4096
        setup = json.loads(socket.send.await_args_list[1].args[0][13:])
        assert "commit" not in setup
        socket.recv.side_effect = None
        socket.recv.return_value = struct.pack(">BIII", 1, 2, 0, 4097)
        with pytest.raises(RehError, match="message limit"):
            await client.receive()
    finally:
        stopped.set()
        await owner.stop_reh()


@pytest.mark.parametrize(
    ("version", "supported"),
    [
        ("1.143.17231", False),
        ("1.143.17232", True),
        ("1.144.0", True),
        ("2.0.0", True),
        ("invalid", False),
    ],
)
async def test_bootstrap_requires_minimum_version_without_commit_pin(
    tmp_path: Path, version: str, supported: bool
) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to test the REH bootstrap")
    runtime = tmp_path / "runtime"
    (runtime / "out").mkdir(parents=True)
    (runtime / "product.json").write_text(
        json.dumps({"version": version, "commit": "different-build"})
    )
    (runtime / "out" / "server-main.js").write_text(
        "console.log('REH started'); setInterval(() => {}, 1000);"
    )
    source = (Path(__file__).parents[2] / "octomate/habitat/reh/server.mjs").read_text()
    with anyio.fail_after(5):
        async with await anyio.open_process(
            [node, "--input-type=module", "-e", source, str(runtime)]
        ) as process:
            assert process.stdin is not None
            assert process.stdout is not None
            assert process.stderr is not None
            if not supported:
                assert await process.wait() != 0
                assert b"or newer" in await process.stderr.receive()
                return
            await process.stdin.send(
                json.dumps(
                    {"runtime": str(tmp_path / "state"), "token": "test"}
                ).encode()
                + b"\n"
            )
            reader = BufferedByteReceiveStream(process.stdout)
            assert await reader.receive_until(b"\n", 1024) == b"REH started"
            await process.stdin.aclose()
            assert await process.wait() == 0


@pytest.mark.parametrize("persistent", [False, True])
async def test_bootstrap_retains_only_configured_data(
    tmp_path: Path, persistent: bool
) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to test the REH bootstrap")
    distribution = tmp_path / "distribution"
    (distribution / "out").mkdir(parents=True)
    (distribution / "product.json").write_text('{"version":"1.143.17232"}')
    (distribution / "out" / "server-main.js").write_text(
        "const fs = require('node:fs');"
        "for (const flag of ['--server-data-dir', '--extensions-dir']) {"
        "  const path = process.argv[process.argv.indexOf(flag) + 1];"
        "  fs.mkdirSync(path, {recursive: true});"
        "  fs.appendFileSync(path + '/retained', 'launch\\n');"
        "}"
        "console.log('REH started'); setInterval(() => {}, 1000);"
    )
    runtime = tmp_path / "runtime"
    data = tmp_path / "data"
    source = (Path(__file__).parents[2] / "octomate/habitat/reh/server.mjs").read_text()
    for launch in range(2):
        async with (
            asyncio.timeout(5),
            await anyio.open_process(
                [node, "--input-type=module", "-e", source, str(distribution)]
            ) as process,
        ):
            assert process.stdin is not None
            assert process.stdout is not None
            await process.stdin.send(
                json.dumps(
                    {
                        "runtime": str(runtime),
                        "data": str(data) if persistent else None,
                        "token": "test",
                    }
                ).encode()
                + b"\n"
            )
            reader = BufferedByteReceiveStream(process.stdout)
            assert await reader.receive_until(b"\n", 1024) == b"REH started"
            (session,) = runtime.iterdir()
            assert (session / "token").stat().st_mode & 0o777 == 0o600
            assert (session / "tmp").stat().st_mode & 0o777 == 0o700
            storage = data if persistent else session
            for directory in ("data", "extensions"):
                assert (storage / directory / "retained").read_text() == (
                    "launch\n" * (launch + 1 if persistent else 1)
                )
            await process.stdin.aclose()
            assert await process.wait() == 0
        assert not list(runtime.iterdir())
        assert data.exists() is persistent


async def test_cancelled_call_preserves_connection_for_cleanup() -> None:
    socket = AsyncMock(spec=ClientConnection)
    closed = asyncio.Event()
    sent = asyncio.Event()
    socket.recv.side_effect = closed.wait
    socket.close.side_effect = closed.set

    async def send(_payload: bytes) -> None:
        sent.set()

    socket.send.side_effect = send
    client = RehClient(socket, max_message_bytes=1024)
    client.reader = asyncio.create_task(client.read_messages())
    pending = asyncio.create_task(client.environment())
    await sent.wait()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    socket.close.assert_not_awaited()
    header, offset = decode(socket.send.await_args_list[-1].args[0][13:])
    assert header == [101, 1]
    assert offset > 0
    assert not client.pending
    await client.close()
    assert client.reader.done()


def test_client_payload_uses_upstream_json_serialization() -> None:
    assert (
        encode({"remoteAuthority": "octomate"})
        == b'\x05\x1e{"remoteAuthority":"octomate"}'
    )


def test_model_payload_decodes_as_a_json_object() -> None:
    payload = RehFailure(name="Unavailable", message="Offline")
    wire = encode(payload)
    assert wire == encode({"name": "Unavailable", "message": "Offline"})
    assert decode(wire) == ({"name": "Unavailable", "message": "Offline"}, len(wire))


async def test_reh_startup_failure_is_reported_and_close_releases_attachment() -> None:
    stream = AsyncMock(spec=ByteStream)
    stream.receive.side_effect = anyio.EndOfStream
    attachment = AsyncMock()
    attachment.__aenter__.return_value = stream
    attachment.__aexit__.return_value = False
    owner = SrtHabitat(
        mode="workspace",
        config=SrtHabitatConfig(reh_dir=Path("/runtime")),
        user_id=uuid7(),
        host_path=Path("/work"),
    )
    owner.prepare_reh = AsyncMock(
        return_value=RehPaths(
            runtime=PurePosixPath("/state"), socket=Path("/state/rpc.sock")
        )
    )
    owner.bootstrap = Mock(return_value=attachment)
    with pytest.raises(RehError, match="before listener readiness"):
        await owner.rpc()
    await owner.stop_reh()
    attachment.__aexit__.assert_awaited_once()
    assert owner.reh.task is None
    assert owner.reh.stream is None


async def test_reh_close_before_start_does_not_launch_a_process() -> None:
    owner = SrtHabitat(
        mode="workspace",
        config=SrtHabitatConfig(),
        user_id=uuid7(),
        host_path=Path("/work"),
    )
    owner.bootstrap = Mock()
    await owner.stop_reh()
    owner.bootstrap.assert_not_called()
    assert owner.reh.ready is None
    assert owner.reh.task is None


async def test_srt_rpc_requires_explicit_runtime_before_startup(
    tmp_path: Path,
) -> None:
    habitat = SrtHabitat(
        mode="workspace", config=SrtHabitatConfig(), user_id=uuid7(), host_path=tmp_path
    )
    with pytest.raises(HabitatError, match="reh_dir"):
        await habitat.rpc()
    assert habitat.settings is None


async def test_srt_reh_only_adds_its_private_socket_and_state(
    habitat: SrtHabitat,
    tmp_path: Path,
) -> None:
    runtime = tmp_path / "reh"
    habitat.config = habitat.config.model_copy(update={"reh_dir": runtime})
    try:
        habitat.configure(habitat.config.executable)
        assert habitat.settings is not None
        settings = Path(await anyio.Path(habitat.settings.name).resolve())
        policy = json.loads((settings / "settings.json").read_text())
        assert policy["network"]["allowLocalBinding"] is False
        assert policy["network"]["allowUnixSockets"] == [str(settings / "reh")]
        assert {"path": str(runtime.resolve()), "literal": True} in policy[
            "filesystem"
        ]["allowRead"]
        assert {"path": str(settings), "literal": True} not in policy["filesystem"][
            "allowWrite"
        ]
        assert {"path": str(settings / "reh"), "literal": True} in policy["filesystem"][
            "allowWrite"
        ]
        assert habitat.reh.client is None
    finally:
        await habitat.stop()


def test_srt_rejects_owner_writable_reh(habitat: SrtHabitat) -> None:
    habitat.config = habitat.config.model_copy(
        update={"reh_dir": habitat.host_path / "reh"}
    )
    with pytest.raises(HabitatError, match="outside owner-writable"):
        habitat.configure(habitat.config.executable)
    assert habitat.settings is None


async def test_slow_subscription_does_not_break_shared_rpc() -> None:
    socket = AsyncMock(spec=ClientConnection)
    client = RehClient(socket, max_message_bytes=1024)
    client.reader = asyncio.current_task()
    async with client.listen(
        "remoteFilesystem", "readFileStream", capacity=1
    ) as events:
        request_id = client.request_id
        client.dispatch([204, request_id], b"first")
        client.dispatch([204, request_id], b"second")
        with pytest.raises(RehError, match="consumer is too slow"):
            await anext(events)
        assert client.failure is None
        assert request_id not in client.listeners
    frame = socket.send.await_args_list[-1].args[0]
    assert decode(frame[13:])[0] == [103, request_id]


async def test_resident_failure_preserves_cause_without_guest_diagnostics(
    habitat: SrtHabitat, monkeypatch: pytest.MonkeyPatch
) -> None:
    failure = RehError("secret guest diagnostic")
    monkeypatch.setattr(habitat, "rpc", AsyncMock(side_effect=failure))
    with pytest.raises(HabitatError, match="Habitat process RPC failed") as caught:
        async with ManagedHabitat.resident(
            habitat, "echo", workdir=str(habitat.host_path)
        ):
            pytest.fail("Failed RPC must not create a process")
    assert caught.value.__cause__ is failure
    assert "secret" not in str(caught.value)
