"""Exercise the process adapter through real PTYs and the terminal RPC contract."""

import asyncio
import errno
import os
import pty
import shutil
import signal
import sys
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock, Mock, PropertyMock

import anyio
import pytest
from anyio import to_thread
from pydantic import BaseModel
from uuid_utils.compat import uuid7
from websockets.asyncio.client import ClientConnection

from octomate.config.habitat import SbxHabitatConfig
from octomate.habitat import HabitatError
from octomate.habitat.reh.client import RehClient, RehError, RpcValue
from octomate.habitat.reh.process import RehProcess
from octomate.habitat.sbx import SbxHabitat
from tests.habitat.test_contracts import IMAGE


class ShellLaunch(BaseModel):
    executable: str
    args: list[str]
    cwd: str


class TerminalLaunch(BaseModel):
    shellLaunchConfig: ShellLaunch


@dataclass
class TerminalPeer:
    node: str
    directory: Path
    client: RehClient = field(
        default_factory=lambda: RehClient(
            AsyncMock(spec=ClientConnection), max_message_bytes=1024
        )
    )
    queues: dict[str, asyncio.Queue[RpcValue]] = field(default_factory=dict)
    launch: ShellLaunch | None = None
    process: asyncio.subprocess.Process | None = None
    reader: asyncio.Task[None] | None = None
    master: int = -1
    env: dict[str, str] = field(default_factory=dict)

    @asynccontextmanager
    async def listen(
        self, channel: str, event: str
    ) -> AsyncGenerator[AsyncIterator[RpcValue]]:
        assert channel == "remoteterminal"
        queue: asyncio.Queue[RpcValue] = asyncio.Queue()
        self.queues[event] = queue

        async def values() -> AsyncIterator[RpcValue]:
            while True:
                yield await queue.get()

        yield values()

    async def call(self, channel: str, command: str, args: RpcValue) -> RpcValue:
        if channel == "remoteFilesystem":
            assert command == "stat"
            assert isinstance(args, list)
            assert isinstance(args[0], dict)
            path = args[0]["path"]
            assert isinstance(path, str)
            info = await anyio.Path(path).stat()
            return {
                "type": 2 if await anyio.Path(path).is_dir() else 1,
                "ctime": info.st_ctime * 1000,
                "mtime": info.st_mtime * 1000,
                "size": info.st_size,
            }
        assert channel == "remoteterminal"
        match command:
            case "$createProcess":
                self.launch = TerminalLaunch.model_validate(args).shellLaunchConfig
                return {"persistentTerminalId": 17}
            case "$start":
                assert self.launch is not None
                self.master, slave = pty.openpty()
                try:
                    self.process = await asyncio.create_subprocess_exec(
                        self.launch.executable,
                        *self.launch.args,
                        cwd=self.launch.cwd,
                        env={
                            "PATH": os.pathsep.join(
                                (str(Path(sys.executable).parent), "/usr/bin", "/bin")
                            ),
                            "HOME": str(self.directory),
                        }
                        | self.env,
                        stdin=slave,
                        stdout=slave,
                        stderr=slave,
                        start_new_session=True,
                    )
                finally:
                    os.close(slave)
                self.reader = asyncio.create_task(self.read())
                return None
            case "$input":
                assert isinstance(args, list)
                assert isinstance(args[1], str)
                await to_thread.run_sync(os.write, self.master, args[1].encode())
                return None
            case "$acknowledgeDataEvent":
                return None
            case "$shutdown":
                await self.close()
                return None
        raise AssertionError(command)

    async def read(self) -> None:
        assert self.process is not None
        try:
            while True:
                await anyio.wait_readable(self.master)
                chunk = os.read(self.master, 4096)
                if not chunk:
                    break
                self.queues["$onProcessDataEvent"].put_nowait(
                    {"id": 17, "event": {"data": chunk.decode()}}
                )
        except OSError as error:
            if error.errno != errno.EIO:
                raise
        finally:
            code = await self.process.wait()
            self.queues["$onProcessExitEvent"].put_nowait({"id": 17, "event": code})

    async def close(self) -> None:
        if self.process is not None and self.process.returncode is None:
            self.process.send_signal(signal.SIGHUP)
            await asyncio.wait_for(self.process.wait(), 4)
        if self.reader is not None:
            await self.reader
        if self.master >= 0:
            os.close(self.master)
            self.master = -1


@pytest.fixture
async def peer(tmp_path: Path) -> AsyncGenerator[TerminalPeer]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the pipe adapter")
    peer = TerminalPeer(node, tmp_path)
    peer.client.call = AsyncMock(side_effect=peer.call)
    peer.client.listen = Mock(side_effect=peer.listen)
    try:
        yield peer
    finally:
        await peer.close()


@pytest.fixture
async def command_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RehClient:
    """Run concurrent commands through real adapters without installing REH."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the pipe adapter")
    control = TerminalPeer(node, tmp_path)
    control.client.call = AsyncMock(side_effect=control.call)

    @asynccontextmanager
    async def connect(
        executable: str,
        command: tuple[str, ...],
        *,
        workdir: str,
        env: dict[str, str] | None,
        stderr: Callable[[str], None] | None,
        stderr_bytes: Callable[[bytes], None] | None = None,
        check: bool = True,
        env_allowlist: tuple[str, ...] | None = None,
    ) -> AsyncGenerator[RehProcess]:
        terminal = TerminalPeer(executable, tmp_path)
        terminal.client.call = AsyncMock(side_effect=terminal.call)
        terminal.client.listen = Mock(side_effect=terminal.listen)
        try:
            async with terminal.client.connect(
                executable,
                command,
                workdir=workdir,
                env=env,
                stderr=stderr,
                stderr_bytes=stderr_bytes,
                check=check,
                env_allowlist=env_allowlist,
            ) as process:
                yield process
        finally:
            await terminal.close()

    control.client.connect = Mock(side_effect=connect)
    monkeypatch.setattr(
        SbxHabitat,
        "reh_directory",
        PropertyMock(return_value=PurePosixPath(node).parent),
    )
    return control.client


async def collect(stream: RehProcess) -> bytes:
    output = bytearray()
    while True:
        try:
            output.extend(await stream.receive(701))
        except anyio.EndOfStream:
            return bytes(output)


@pytest.mark.parametrize("size", [256, 256 * 1024])
async def test_binary_stdio_stderr_and_eof(peer: TerminalPeer, size: int) -> None:
    peer.env["AGENT_SETTING"] = "inherited"
    source = 'import os,sys; assert os.environ["AGENT_SETTING"] == "inherited"; assert not any(os.isatty(i) for i in range(3)); data=sys.stdin.buffer.read(); sys.stdout.buffer.write(data); sys.stderr.write("diagnostic\\nlast line")'
    errors: list[str] = []
    async with peer.client.connect(
        peer.node,
        (sys.executable, "-c", source),
        workdir=str(peer.directory),
        env=None,
        stderr=errors.append,
    ) as process:
        result = asyncio.create_task(collect(process))
        await process.send(bytes(range(256)) * (size // 256))
        await process.send_eof()
        assert await result == bytes(range(256)) * (size // 256)
    assert errors == ["diagnostic", "last line"]
    assert process.exited.result().code == 0


async def test_resident_launches_through_rpc(
    peer: TerminalPeer, monkeypatch: pytest.MonkeyPatch
) -> None:
    habitat = SbxHabitat(
        mode="hosted",
        config=SbxHabitatConfig(image=IMAGE),
        user_id=uuid7(),
        host_path=peer.directory,
    )
    habitat.rpc = AsyncMock(return_value=peer.client)
    monkeypatch.setattr(
        SbxHabitat,
        "reh_directory",
        PropertyMock(return_value=PurePosixPath(peer.node).parent),
    )
    habitat.bootstrap = Mock(side_effect=AssertionError("Harness launch must use RPC"))
    source = 'import os; print(os.getcwd()); print(os.environ["PROBE"])'
    async with habitat.resident(
        sys.executable,
        "-c",
        source,
        workdir=str(peer.directory),
        env={"PROBE": "present"},
    ) as process:
        assert isinstance(process, RehProcess)
        assert (await collect(process)).decode().splitlines() == [
            str(peer.directory),
            "present",
        ]
    habitat.rpc.assert_awaited_once()
    with pytest.raises(HabitatError, match="Habitat process RPC failed") as caught:
        async with habitat.resident(
            sys.executable, "-c", "raise SystemExit(7)", workdir=str(peer.directory)
        ) as process:
            await process.send_eof()
    assert isinstance(caught.value.__cause__, RehError)
    assert "exit 7" in str(caught.value.__cause__)


async def test_unsuccessful_exit_preserves_stderr(peer: TerminalPeer) -> None:
    errors: list[str] = []
    with pytest.raises(RehError, match="exit 7"):
        async with peer.client.connect(
            peer.node,
            (
                sys.executable,
                "-c",
                'import sys; print("problem", file=sys.stderr); sys.exit(7)',
            ),
            workdir=str(peer.directory),
            env=None,
            stderr=errors.append,
        ) as process:
            assert await collect(process) == b""
    assert errors == ["problem"]


async def test_missing_executable_fails_startup(peer: TerminalPeer) -> None:
    with pytest.raises(RehError, match="ENOENT"):
        async with peer.client.connect(
            peer.node,
            ("/missing/octomate-program",),
            workdir=str(peer.directory),
            env=None,
            stderr=None,
        ):
            pytest.fail("Missing program was accepted")


@pytest.mark.parametrize("cancel", [False, True])
async def test_context_exit_reaps_descendants(peer: TerminalPeer, cancel: bool) -> None:
    source = 'import os,subprocess,time; child=subprocess.Popen(["sleep","60"]); print(str(os.getpid())+" "+str(child.pid), flush=True); time.sleep(60)'
    pids: list[int] = []
    ready = asyncio.Event()

    async def run() -> None:
        async with peer.client.connect(
            peer.node,
            (sys.executable, "-c", source),
            workdir=str(peer.directory),
            env=None,
            stderr=None,
        ) as process:
            line = bytearray()
            while b"\n" not in line:
                line.extend(await process.receive())
            pids.extend(map(int, line.split()))
            ready.set()
            if cancel:
                await asyncio.Event().wait()
            raise ValueError("caller failed")

    task = asyncio.create_task(run())
    await asyncio.wait_for(ready.wait(), 10)
    if cancel:
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancel else ValueError):
        await task
    for pid in pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


@pytest.mark.parametrize("repeated", [False, True])
async def test_cancelled_creation_releases_the_allocated_terminal(
    repeated: bool,
) -> None:
    client = RehClient(AsyncMock(spec=ClientConnection), max_message_bytes=1024)
    creating = asyncio.Event()
    release = asyncio.Event()

    async def call(channel: str, command: str, args: RpcValue) -> RpcValue:
        if command == "$createProcess":
            creating.set()
            await release.wait()
            return {"persistentTerminalId": 31}
        assert (channel, command, args) == ("remoteterminal", "$shutdown", [31, True])
        return None

    client.call = AsyncMock(side_effect=call)
    task = asyncio.create_task(client.create_process({}))
    await creating.wait()
    task.cancel()
    if repeated:
        await asyncio.sleep(0)
        task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    client.call.assert_awaited_with("remoteterminal", "$shutdown", [31, True])


async def test_failed_output_consumer_releases_paused_adapter(
    peer: TerminalPeer,
) -> None:
    def reject_output(data: bytes) -> None:
        raise ValueError("consumer stopped")

    source = "import sys\nwhile True: sys.stderr.buffer.write(b'x' * 65536)"
    with pytest.raises(ValueError, match="consumer stopped"):
        async with peer.client.connect(
            peer.node,
            (sys.executable, "-c", source),
            workdir=str(peer.directory),
            env=None,
            stderr=None,
            stderr_bytes=reject_output,
        ) as process:
            await process.receive()
    assert peer.process is not None
    assert peer.process.returncode == 0


async def test_cancellation_drains_backpressure_before_reaping(
    peer: TerminalPeer,
) -> None:
    started = asyncio.Event()
    source = 'import os,sys,time; print(os.getpid(),flush=True); sys.stdout.buffer.write(b"x" * 4194304); sys.stdout.flush(); time.sleep(60)'
    pid = 0

    async def run() -> None:
        nonlocal pid
        async with peer.client.connect(
            peer.node,
            (sys.executable, "-c", source),
            workdir=str(peer.directory),
            env=None,
            stderr=None,
        ) as process:
            prefix = bytearray()
            while b"\n" not in prefix:
                prefix.extend(await process.receive())
            pid = int(prefix.split(b"\n")[0])
            async with asyncio.timeout(5):
                # Wait for real child output to fill the deliberately bounded queue.
                while not process.output.full():  # noqa: ASYNC110
                    await asyncio.sleep(0.01)
            started.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(run())
    await asyncio.wait_for(started.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
