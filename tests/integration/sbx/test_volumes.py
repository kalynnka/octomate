"""Explicit local VM acceptance of the owner's mounted storage root."""

import json
import os
from contextlib import AsyncExitStack
from shlex import quote

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate.config.habitat import SbxHabitatConfig
from octomate.habitat.sbx import SbxHabitat
from octomate.managers.habitat import HabitatManager
from octomate.nerve import Nerve
from octomate.schemas.habitat import InvocationScope
from tests.integration.sbx import remove_sandbox
from tests.support.managers import a_thread, a_workspace_manager
from tests.support.users import a_user


@pytest.mark.timeout(600)
async def test_memory_is_shared_across_named_habitats_and_survives_restart(
    in_memory_engine: AsyncEngine,
    sbx_cleanup: AsyncExitStack,
) -> None:
    image = os.environ.get("SBX_TEST_IMAGE")
    if not image:
        pytest.fail("Set SBX_TEST_IMAGE to the immutable SDK image reference")
    alice, bob = await a_user("alice"), await a_user("bob")
    workspaces = a_workspace_manager()
    managers = {
        name: HabitatManager(
            SbxHabitatConfig(image=image), Nerve(), workspaces, name=name
        )
        for name in ("first", "second")
    }
    scope = InvocationScope(user_id=alice.id, conversation_id=uuid7())
    for manager in managers.values():
        sandbox = manager.residence(scope).habitat
        assert isinstance(sandbox, SbxHabitat)
        sbx_cleanup.push_async_callback(remove_sandbox, sandbox)
        sbx_cleanup.push_async_callback(manager.close)
    memories = (".claude/memory", ".codex/memories", ".codex/memories_v2")
    boots: list[str] = []
    async with workspaces.open(await a_thread("bob"), None, bob.id) as other:
        other_config = other.volumes.get("config")
        assert other_config is not None
        canary = other_config.path / "private-note"
        canary.write_text("Bob's private notes")
        for turn, name in enumerate(("first", "second", "first")):
            manager = managers[name]
            async with (
                workspaces.open(await a_thread(str(turn)), None, alice.id) as workspace,
                manager.enter(scope, uuid7()) as residence,
            ):
                habitat = residence.habitat
                volume = workspace.volumes.get("config")
                assert volume is not None
                config = habitat.path(volume)
                result = await habitat.run(
                    [
                        "python",
                        "-c",
                        "import sys; from pathlib import Path; "
                        "root=Path(sys.argv[1]); turn=int(sys.argv[2]); "
                        "assert not Path(sys.argv[3]).exists()\n"
                        "for directory in sys.argv[4:]:\n"
                        "    note=root / directory / 'MEMORY.md'\n"
                        "    if turn == 0:\n"
                        "        note.parent.mkdir(parents=True, exist_ok=True)\n"
                        "        note.write_text('Alice notes')\n"
                        "    assert note.read_text() == 'Alice notes'\n"
                        "print(Path('/proc/sys/kernel/random/boot_id').read_text().strip())",
                        str(config),
                        str(turn),
                        str(canary),
                        *memories,
                    ],
                    workdir=str(habitat.path(workspace.volume)),
                )
                assert result.exit_code == 0, result.stderr
                boots.append(result.stdout.strip())
            assert not workspace.path.exists()
            await manager.stop(residence)
    assert len(set(boots)) == 3


@pytest.mark.timeout(600)
async def test_guest_writes_land_in_the_owners_volumes_and_nowhere_else(
    in_memory_engine: AsyncEngine,
    sbx_cleanup: AsyncExitStack,
) -> None:
    image = os.environ.get("SBX_TEST_IMAGE")
    if not image:
        pytest.fail("Set SBX_TEST_IMAGE to the immutable SDK image reference")
    owner, other = await a_user("owner"), await a_user("other")
    workspaces = a_workspace_manager()
    manager = HabitatManager(SbxHabitatConfig(image=image), Nerve(), workspaces)
    scope = InvocationScope(user_id=owner.id, conversation_id=uuid7())
    sandbox = manager.residence(scope).habitat
    assert isinstance(sandbox, SbxHabitat)
    try:
        async with (
            workspaces.open(await a_thread("theirs"), None, other.id) as theirs,
            workspaces.open(await a_thread(), None, owner.id) as workspace,
            manager.enter(scope, uuid7()),
        ):
            cache = workspace.volumes.get("cache")
            config = workspace.volumes.get("config")
            mirror = await workspace.volume.mirror
            assert cache is not None
            assert config is not None
            assert mirror is not None
            # The kit puts the agent's credential file in the configuration
            # volume, holding only the proxy's placeholder tokens.
            credential = json.loads(
                (config.path / ".claude" / ".credentials.json").read_text()
            )
            assert credential["claudeAiOauth"]["accessToken"] == (
                "sk-ant-oat01-proxy-managed"
            )
            assert mirror.path.is_dir()
            await sandbox.control(
                "exec",
                "--workdir",
                str(sandbox.path(workspace.volume)),
                sandbox.id,
                "sh",
                "-c",
                f"printf tree > written.txt && "
                f"printf cache > {quote(str(sandbox.path(cache) / 'written.txt'))}",
            )
            assert (workspace.path / "written.txt").read_text() == "tree"
            assert (cache.path / "written.txt").read_text() == "cache"
            # A volume made after the sandbox exists is seen through the same mount.
            async with workspaces.open(
                await a_thread("later"), None, owner.id
            ) as later:
                (later.path / "host.txt").write_text("later")
                seen = await sandbox.control(
                    "exec",
                    sandbox.id,
                    "cat",
                    str(sandbox.path(later.volume) / "host.txt"),
                )
                assert seen == b"later"
            hidden = await sandbox.control(
                "exec",
                sandbox.id,
                "sh",
                "-c",
                f"test -e {quote(str(mirror.path))} || "
                f"test -e {quote(str(theirs.path))} || printf hidden",
            )
            assert hidden == b"hidden"
    finally:
        for state in manager.residences.values():
            backend = state.habitat
            if isinstance(backend, SbxHabitat) and backend.managed:
                sbx_cleanup.push_async_callback(remove_sandbox, backend)
        sbx_cleanup.push_async_callback(manager.close)
