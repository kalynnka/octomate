"""Explicit local VM acceptance with disposable identities and owner-scoped volumes."""

import asyncio
import os
from contextlib import AsyncExitStack
from pathlib import PurePosixPath

import anyio
import pytest
from anyio.streams.buffered import BufferedByteReceiveStream
from uuid_utils.compat import uuid7

from octomate.config.habitat import SbxHabitatConfig
from octomate.habitat import HabitatError
from octomate.habitat.reh.commands import RemoteCommands
from octomate.habitat.reh.process import ProcessExit
from octomate.habitat.sbx import SbxHabitat
from octomate.managers.habitat import HabitatManager
from octomate.nerve import Nerve
from octomate.schemas.habitat import InvocationScope
from tests.integration.sbx import a_home_volume, remove_sandbox
from tests.support.managers import a_workspace_manager


@pytest.mark.timeout(180)
async def test_cancelled_command_preserves_concurrent_invocation(
    sbx_cleanup: AsyncExitStack,
) -> None:
    image = os.environ.get("SBX_TEST_IMAGE")
    if not image:
        pytest.fail("Set SBX_TEST_IMAGE to the immutable SDK image reference")
    workspaces = a_workspace_manager()
    manager = HabitatManager(
        SbxHabitatConfig(image=image), Nerve(), workspaces, volumes=workspaces.volumes
    )
    owner = InvocationScope(user_id=uuid7(), conversation_id=uuid7())
    sibling = owner.model_copy(update={"conversation_id": uuid7()})
    state = manager.residence(owner)
    sandbox = state.habitat
    assert isinstance(sandbox, SbxHabitat)
    sbx_cleanup.push_async_callback(remove_sandbox, sandbox)
    sbx_cleanup.push_async_callback(manager.close)
    first_id, peer_id = uuid7(), uuid7()
    ready = {first_id: asyncio.Event(), peer_id: asyncio.Event()}
    output = {first_id: bytearray(), peer_id: bytearray()}

    async def run(scope: InvocationScope, *, peer: bool) -> ProcessExit:
        key = peer_id if peer else first_id

        async with (
            manager.enter(scope, key, a_home_volume(manager, scope)) as residence,
            AsyncExitStack() as resources,
        ):
            assert residence is state
            client = await sandbox.rpc()
            process = await resources.enter_async_context(
                client.connect(
                    str(sandbox.reh_directory / "node"),
                    (
                        "python",
                        "-u",
                        "-c",
                        "import os,time; from pathlib import Path; "
                        "print(os.getpid(), flush=True)\n"
                        "while not Path('release-peer').exists(): time.sleep(0.02)\n"
                        "print('peer-completed')",
                    ),
                    workdir=str(sandbox.mount_path),
                    env=None,
                    stderr=None,
                    check=False,
                    env_allowlist=RemoteCommands.env_allowlist,
                )
            )
            await process.send_eof()
            async for chunk in process:
                output[key].extend(chunk)
                if b"\n" in output[key]:
                    ready[key].set()
            return await asyncio.shield(process.exited)

    first = asyncio.create_task(run(owner, peer=False))
    peer = asyncio.create_task(run(sibling, peer=True))
    try:
        with anyio.fail_after(120):
            await ready[first_id].wait()
            await ready[peer_id].wait()
        assert state.invocations == {first_id, peer_id}
        first_pid = int(output[first_id])
        peer_pid = int(output[peer_id])
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert state.invocations == {peer_id}
        assert state.status.phase == "ready"
        assert state.idle is None
        assert not peer.done()
        proof = await sandbox.run(
            [
                "python",
                "-c",
                "import os,sys; from pathlib import Path; "
                "assert not Path('/proc/' + sys.argv[1]).exists(); "
                "os.kill(int(sys.argv[2]), 0); "
                "Path('release-peer').write_text('retained')",
                str(first_pid),
                str(peer_pid),
            ],
            workdir=str(sandbox.mount_path),
        )
        assert proof.exit_code == 0, proof.stderr
        assert (await peer).code == 0
        assert output[peer_id].endswith(b"peer-completed\n")
        assert not state.invocations
        async with manager.enter(
            owner, uuid7(), a_home_volume(manager, owner)
        ) as resumed:
            assert resumed is state
            result = await sandbox.run(
                ["cat", "release-peer"], workdir=str(sandbox.mount_path)
            )
            assert result.stdout == "retained"
    finally:
        for task in (first, peer):
            if not task.done():
                task.cancel()
        await asyncio.gather(first, peer, return_exceptions=True)


@pytest.mark.timeout(600)
async def test_manual_release_replaces_stale_mounts_and_preserves_the_profile(
    sbx_cleanup: AsyncExitStack,
) -> None:
    workspaces = a_workspace_manager()
    manager = HabitatManager(
        SbxHabitatConfig(image=os.environ["SBX_TEST_IMAGE"]),
        Nerve(),
        workspaces,
        volumes=workspaces.volumes,
    )
    scope = InvocationScope(user_id=uuid7(), conversation_id=uuid7())
    residence = manager.residence(scope)
    sandbox = residence.habitat
    assert isinstance(sandbox, SbxHabitat)
    sbx_cleanup.push_async_callback(remove_sandbox, sandbox)
    sbx_cleanup.push_async_callback(manager.close)
    profile = a_home_volume(manager, scope)
    (profile.path / "memory.txt").write_text("retained")
    sandbox.mounts["home"] = PurePosixPath("/volumes/home")
    await sandbox.start()
    await sandbox.stop()
    with pytest.raises(HabitatError, match="mounts differ"):
        async with manager.enter(scope, uuid7(), profile):
            pytest.fail("Stale sandbox was reused")
    await manager.stop(residence, reason="release")
    assert (
        sandbox.id
        not in (await sandbox.control("ls", quiet=True)).decode().splitlines()
    )
    async with manager.enter(scope, uuid7(), profile):
        result = await sandbox.run(
            ["cat", "memory.txt"], workdir=str(sandbox.path(profile))
        )
        assert result.stdout == "retained"


@pytest.mark.timeout(600)
async def test_command_attachment_reuse_and_stop_start_persistence(
    sbx_cleanup: AsyncExitStack,
) -> None:
    image = os.environ.get("SBX_TEST_IMAGE")
    if not image:
        pytest.fail("Set SBX_TEST_IMAGE to the immutable SDK image reference")
    workspaces = a_workspace_manager()
    manager = HabitatManager(
        SbxHabitatConfig(image=image), Nerve(), workspaces, volumes=workspaces.volumes
    )
    owner = InvocationScope(user_id=uuid7(), conversation_id=uuid7())
    other = InvocationScope(user_id=uuid7(), conversation_id=uuid7())
    sandbox = manager.residence(owner).habitat
    assert isinstance(sandbox, SbxHabitat)
    existing = (await sandbox.control("ls", "--quiet")).decode().splitlines()
    assert manager.residence(owner).habitat.id not in existing
    assert manager.residence(other).habitat.id not in existing
    try:
        async with manager.enter(
            owner, uuid7(), a_home_volume(manager, owner)
        ) as first:
            async with sandbox.resident(
                "cat", workdir="/home/agent/workspace"
            ) as stream:
                await stream.send(b"ready\n")
                assert (
                    await BufferedByteReceiveStream(stream).receive_until(b"\n", 64)
                    == b"ready"
                )
                await stream.send_eof()
            assert len(first.invocations) == 1
            async with manager.enter(
                owner, uuid7(), a_home_volume(manager, owner)
            ) as peer:
                assert first is peer
                assert first.status.phase == "ready"
                assert len(first.invocations) == 2
            async with manager.enter(
                other, uuid7(), a_home_volume(manager, other)
            ) as second:
                assert first.habitat.id != second.habitat.id
            await sandbox.control(
                "exec",
                "--workdir",
                "/home/agent/workspace",
                first.habitat.id,
                "python",
                "-c",
                "from pathlib import Path; "
                "Path('uncommitted.txt').write_text('retained'); "
                "tool = Path('/home/agent/custom-tool'); "
                "tool.write_text('#!/bin/sh\\nprintf installed'); tool.chmod(0o755); "
                "Path('/home/agent/session-sentinel').write_text('session')",
            )
        assert not first.invocations
        await manager.stop(manager.residence(owner))
        assert manager.status(owner).phase == "stopped"
        async with manager.enter(
            owner, uuid7(), a_home_volume(manager, owner)
        ) as restarted:
            output = await sandbox.control(
                "exec",
                "--workdir",
                "/home/agent/workspace",
                restarted.habitat.id,
                "python",
                "-c",
                "from pathlib import Path; "
                "assert Path('uncommitted.txt').read_text() == 'retained'; "
                "assert Path('/home/agent/custom-tool').stat().st_mode & 0o111; "
                "assert Path('/home/agent/session-sentinel').read_text() == 'session'; "
                "print('persistent')",
            )
            assert output.strip() == b"persistent"
            assert (
                await sandbox.control(
                    "exec", restarted.habitat.id, "/home/agent/custom-tool"
                )
            ).strip() == b"installed"
    finally:
        for state in manager.residences.values():
            backend = state.habitat
            if isinstance(backend, SbxHabitat) and backend.managed:
                sbx_cleanup.push_async_callback(remove_sandbox, backend)
        sbx_cleanup.push_async_callback(manager.close)
