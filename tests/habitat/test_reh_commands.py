"""Command contracts over the real Node pipe adapter and terminal RPC interface."""

import asyncio
import os
import signal
import sys
from unittest.mock import AsyncMock

import anyio
import pytest
from pydantic_ai.workspaces import (
    WorkspaceOutputLimitError,
    WorkspaceTimeoutError,
    WorkspaceUnavailableError,
)

from octomate.habitat.reh.client import RpcValue
from octomate.habitat.reh.commands import RemoteCommands
from octomate.habitat.reh.process import RehProcess
from tests.habitat.test_reh_process import TerminalPeer
from tests.habitat.test_reh_process import peer as peer


@pytest.fixture
def commands(peer: TerminalPeer) -> RemoteCommands:
    return RemoteCommands(peer.client, peer.node, str(peer.directory))


async def check_remote_commands(commands: RemoteCommands) -> None:
    result = await commands.run(
        [
            commands.node,
            "-e",
            "if (!process.env.PATH || process.env.TERM || process.env.PROBE !== 'rpc-command') process.exit(1); "
            "process.stdout.write('output'); process.stderr.write('diagnostic'); process.exitCode = 7",
        ],
        env={"PROBE": "rpc-command"},
    )
    assert (result.exit_code, result.stdout, result.stderr) == (
        7,
        "output",
        "diagnostic",
    )
    assert (await commands.run(["/missing/octomate-command"])).exit_code == 127
    for overflow in (False, True):
        source = "console.log(process.pid); "
        source += (
            "process.stderr.write('x'.repeat(11 * 1024 * 1024)); "
            if overflow
            else "process.stderr.write('before'); "
        )
        if not overflow:
            source += "setInterval(() => {}, 1000)"
        expected = WorkspaceOutputLimitError if overflow else WorkspaceTimeoutError
        with pytest.raises(expected) as failure:
            await commands.run([commands.node, "-e", source], timeout=2)
        pid = int(failure.value.stdout.strip())
        assert failure.value.stderr == ("x" * 65536 if overflow else "before")
        result = await commands.run(
            [
                commands.node,
                "-e",
                f"try {{ process.kill({pid}, 0); process.exitCode = 1 }} "
                "catch (error) { if (error.code !== 'ESRCH') throw error }",
            ]
        )
        assert result.exit_code == 0


@pytest.mark.parametrize("streams", [(11, 0), (0, 11), (6, 6)])
@pytest.mark.parametrize("exit_immediately", [False, True])
async def test_output_limit_reaps_child_and_retains_previews(
    commands: RemoteCommands,
    peer: TerminalPeer,
    streams: tuple[int, int],
    exit_immediately: bool,
) -> None:
    source = (
        "import os,sys,time; from pathlib import Path; "
        "Path('command.pid').write_text(str(os.getpid())); "
        f"sys.stdout.buffer.write(b'x'*({streams[0]}*1024*1024)); sys.stdout.flush(); "
        f"sys.stderr.buffer.write(b'y'*({streams[1]}*1024*1024)); sys.stderr.flush(); "
        f"time.sleep({0 if exit_immediately else 30})"
    )
    with pytest.raises(WorkspaceOutputLimitError) as failure:
        await commands.run([sys.executable, "-c", source])
    assert failure.value.limit == 10 * 1024 * 1024
    assert failure.value.stdout == ("x" * 65536 if streams[0] else "")
    assert failure.value.stderr == ("y" * 65536 if streams[1] else "")
    pid = int((peer.directory / "command.pid").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


async def test_command_environment_is_minimal_and_overridable(
    commands: RemoteCommands, peer: TerminalPeer
) -> None:
    peer.env = {
        "REH_INTERNAL_SECRET": "must-not-leak",
        "HTTPS_PROXY": "http://guest-proxy:1234",
        "LANG": "C",
    }
    result = await commands.run(
        'printf "%s/%s/%s/%s/%s" "$HOME" "$HTTPS_PROXY" "$LANG" '
        '"${REH_INTERNAL_SECRET-unset}" "$EXPLICIT"',
        shell=True,
        env={"LANG": "override", "EXPLICIT": "present"},
    )
    assert (
        result.stdout
        == f"{peer.directory}/http://guest-proxy:1234/override/unset/present"
    )
    assert result.exit_code == 0


@pytest.mark.parametrize("directory", [False, True])
async def test_missing_or_non_directory_cwd_fails_before_launch(
    peer: TerminalPeer, directory: bool
) -> None:
    path = peer.directory / "cwd"
    if not directory:
        path.touch()
    commands = RemoteCommands(peer.client, peer.node, str(path))
    with pytest.raises(WorkspaceUnavailableError):
        await commands.run(["pwd"])
    assert peer.launch is None


async def test_deleted_cwd_is_unavailable_after_exit(
    commands: RemoteCommands, peer: TerminalPeer
) -> None:
    cwd = peer.directory / "cwd"
    cwd.mkdir()
    commands.cwd = str(cwd)
    with pytest.raises(WorkspaceUnavailableError):
        await commands.run([sys.executable, "-c", "import os; os.rmdir(os.getcwd())"])


async def test_non_executable_is_exit_126(
    commands: RemoteCommands, peer: TerminalPeer
) -> None:
    program = peer.directory / "no-execute"
    program.write_text("#!/bin/sh\nexit 0\n")
    result = await commands.run([str(program)])
    assert result.exit_code == 126
    assert result.stderr


async def test_stdin_is_closed_and_signal_is_negative(commands: RemoteCommands) -> None:
    result = await commands.run(
        [sys.executable, "-c", "import sys; print(repr(sys.stdin.buffer.read()))"]
    )
    assert result.stdout == "b''\n"
    result = await commands.run(
        [sys.executable, "-c", "import os,signal; os.kill(os.getpid(),signal.SIGTERM)"]
    )
    assert result.exit_code == -signal.SIGTERM


async def test_output_backpressure_does_not_block_stdin_close(
    commands: RemoteCommands, monkeypatch: pytest.MonkeyPatch
) -> None:
    output_ready = asyncio.Event()
    dispatch = RehProcess.dispatch
    send_eof = RehProcess.send_eof
    chunks = 0

    async def dispatch_output(process: RehProcess, line: str) -> None:
        nonlocal chunks
        if '"type":"stdout"' in line:
            chunks += 1
            if chunks > process.output.maxsize:
                output_ready.set()
        await dispatch(process, line)

    async def close_after_output(process: RehProcess) -> None:
        await output_ready.wait()
        await send_eof(process)

    monkeypatch.setattr(RehProcess, "dispatch", dispatch_output)
    monkeypatch.setattr(RehProcess, "send_eof", close_after_output)
    with anyio.fail_after(5):
        result = await commands.run(
            [
                sys.executable,
                "-c",
                "import sys,time; "
                "[(print('output', flush=True), time.sleep(0.01)) for _ in range(32)]; "
                "print(repr(sys.stdin.read()))",
            ]
        )
    assert result.exit_code == 0
    assert result.stdout == "output\n" * 32 + "''\n"


async def test_cancellation_reaps_child(
    commands: RemoteCommands, peer: TerminalPeer
) -> None:
    running = asyncio.create_task(
        commands.run("echo $$ > command.pid; exec sleep 30", shell=True)
    )
    try:
        with anyio.fail_after(10):
            # The child publishes its PID in the test-owned directory.
            while not (peer.directory / "command.pid").exists():  # noqa: ASYNC110
                await asyncio.sleep(0.02)
        pid = int((peer.directory / "command.pid").read_text())
    finally:
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert (
        await commands.run(["printf", "still-connected"])
    ).stdout == "still-connected"


async def test_repeated_cancellation_waits_for_child_cleanup(
    commands: RemoteCommands, peer: TerminalPeer
) -> None:
    terminating, release = asyncio.Event(), asyncio.Event()
    interrupted = asyncio.Event()

    async def call(channel: str, command: str, args: RpcValue) -> RpcValue:
        if command == "$input" and isinstance(args, list):
            frame = args[1]
            if isinstance(frame, str) and '"type":"terminate"' in frame:
                terminating.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    interrupted.set()
                    raise
        return await peer.call(channel, command, args)

    peer.client.call = AsyncMock(side_effect=call)
    running = asyncio.create_task(
        commands.run("echo $$ > command.pid; exec sleep 30", shell=True)
    )
    try:
        with anyio.fail_after(10):
            # The child publishes its PID in the test-owned directory.
            while not (peer.directory / "command.pid").exists():  # noqa: ASYNC110
                await asyncio.sleep(0.02)
            pid = int((peer.directory / "command.pid").read_text())
            running.cancel()
            await terminating.wait()
            running.cancel()
            await asyncio.sleep(0)
            assert not running.done()
            assert not interrupted.is_set()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await running
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        assert (await commands.run(["printf", "alive"])).stdout == "alive"
    finally:
        release.set()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.parametrize("transient", [False, True])
async def test_signal_denial_is_retried_after_reaping(
    commands: RemoteCommands, peer: TerminalPeer, transient: bool
) -> None:
    prefix = (
        "import { writeFileSync } from 'node:fs'; "
        "const originalKill = process.kill.bind(process); let denied = false; "
        "process.kill = (pid, name) => { "
        f"if (name === 'SIGTERM' && ({'!denied' if transient else 'true'})) {{ "
        "denied = true; writeFileSync('terminate-requested', ''); "
        + ("originalKill(pid, name); " if transient else "")
        + "throw Object.assign(new Error('signal refused'), { code: 'EPERM' }); } "
        "return originalKill(pid, name); };\n"
    )

    async def call(channel: str, command: str, args: RpcValue) -> RpcValue:
        result = await peer.call(channel, command, args)
        if command == "$createProcess":
            assert peer.launch is not None
            peer.launch.args[-1] = prefix + peer.launch.args[-1]
        return result

    peer.client.call = AsyncMock(side_effect=call)
    running = asyncio.create_task(
        commands.run(
            [
                sys.executable,
                "-c",
                "import time; from pathlib import Path; Path('ready').touch()\n"
                "while not Path('terminate-requested').exists(): time.sleep(0.01)",
            ]
        )
    )
    try:
        with anyio.fail_after(10):
            # Exercise signal denial only after the child has started.
            while not (peer.directory / "ready").exists():  # noqa: ASYNC110
                await asyncio.sleep(0.02)
        running.cancel()
        expected = asyncio.CancelledError if transient else WorkspaceUnavailableError
        with pytest.raises(expected):
            await running
    finally:
        (peer.directory / "terminate-requested").touch()
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
