"""Explicit local VM acceptance of the owner's mounted storage root."""

import os
from contextlib import AsyncExitStack
from shlex import quote
from unittest.mock import AsyncMock

import pytest
from openai_codex import CodexConfig
from openai_codex.generated.v2_all import (
    CommandExecResponse,
    SkillsListResponse,
    ThreadStartParams,
)
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate.config.habitat import SbxHabitatConfig
from octomate.habitat.sbx import SbxHabitat
from octomate.managers.habitat import HabitatManager, HabitatPool
from octomate.managers.invocation import Invocation
from octomate.nerve import Nerve
from octomate.schemas.conversation import Conversation
from octomate.schemas.habitat import InvocationScope
from octomate.schemas.workspaces import Workspace
from tentacles.codex.client import SharedCodex
from tentacles.codex.ink import (
    DRIVEN_CONFIG_OVERRIDES,
    WORKSPACE_PROFILE_NAME,
)
from tests.integration.sbx import a_home_volume, remove_sandbox
from tests.support.managers import a_thread, a_workspace_manager
from tests.support.users import a_user


@pytest.mark.timeout(600)
async def test_memory_is_shared_by_sbx_names_and_survives_restart(
    in_memory_engine: AsyncEngine,
    sbx_cleanup: AsyncExitStack,
) -> None:
    image = os.environ.get("SBX_TEST_IMAGE")
    if not image:
        pytest.fail("Set SBX_TEST_IMAGE to the immutable SDK image reference")
    alice, bob = await a_user("alice"), await a_user("bob")
    workspaces = a_workspace_manager()
    manager = HabitatManager(
        config={name: SbxHabitatConfig(image=image) for name in ("first", "second")},
        nerve=Nerve(),
        workspaces=workspaces,
        volumes=workspaces.volumes,
    )
    scope = InvocationScope(user_id=alice.id, conversation_id=uuid7())
    for name in ("first", "second"):
        sandbox = manager.pool(name).residence(scope).habitat
        assert isinstance(sandbox, SbxHabitat)
        sbx_cleanup.push_async_callback(remove_sandbox, sandbox)
    sbx_cleanup.push_async_callback(manager.close)
    memories = (".claude/memory", ".codex/memories", ".future-agent/state")
    boots: list[str] = []
    async with workspaces.open(
        await a_thread("bob"), None, bob.id, habitat="sbx"
    ) as other:
        other_home = other.home
        assert other_home is not None
        canary = other_home.path / "private-note"
        canary.write_text("Bob's private notes")
        for turn, name in enumerate(("first", "second", "first")):
            pool = manager.pool(name)
            async with (
                workspaces.open(
                    await a_thread(str(turn)),
                    None,
                    alice.id,
                    habitat=pool.type,
                ) as workspace,
                pool.enter(scope, uuid7(), *workspace.volumes) as residence,
            ):
                habitat = residence.habitat
                volume = workspace.home
                assert volume is not None
                home = habitat.path(volume)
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
                        str(home),
                        str(turn),
                        str(canary),
                        *memories,
                    ],
                    workdir=str(habitat.path(workspace.volume)),
                )
                assert result.exit_code == 0, result.stderr
                boots.append(result.stdout.strip())
            assert not workspace.path.exists()
            await pool.stop(residence)
    assert len(set(boots)) == 3


@pytest.mark.timeout(600)
async def test_host_credentials_stay_private_during_install_use_and_restart(
    sbx_cleanup: AsyncExitStack,
) -> None:
    image = os.environ.get("SBX_TEST_IMAGE")
    if not image:
        pytest.fail("Set SBX_TEST_IMAGE to the immutable SDK image reference")
    workspaces = a_workspace_manager()
    pool = HabitatPool(
        name="default",
        config=SbxHabitatConfig(image=image, internet_access=False),
        nerve=Nerve(),
        workspaces=workspaces,
        volumes=workspaces.volumes,
    )
    scope = InvocationScope(user_id=uuid7(), conversation_id=uuid7())
    residence = pool.residence(scope)
    sandbox = residence.habitat
    assert isinstance(sandbox, SbxHabitat)
    sbx_cleanup.push_async_callback(remove_sandbox, sandbox)
    sbx_cleanup.push_async_callback(pool.close)
    home = a_home_volume(pool, scope)
    home.protected_paths = [
        ".codex/auth.json",
        ".codex/auth.lock",
        ".claude/.credentials.json",
        ".dsh/.credentials.yaml",
        ".extra/token",
    ]
    paths = [*home.protected_paths, ".codex/config.toml", ".future/undeclared"]
    legacy_home = sandbox.host_path / "home"
    srt_home = sandbox.host_path / "profiles/srt"
    for name in paths:
        path = legacy_home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("host-before-install")
        (srt_home / name).parent.mkdir(parents=True, exist_ok=True)
        (srt_home / name).write_text("host-srt")
    for turn in ("install", "running", "restart"):
        if turn == "restart":
            await pool.stop(residence)
        async with pool.enter(scope, uuid7(), home):
            for name in paths:
                path = legacy_home / name
                assert path.read_text() == "host-before-install"
                path.write_text("host-after-update")
            result = await sandbox.run(
                [
                    "python",
                    "-c",
                    "from pathlib import Path; import sys\n"
                    "for name in sys.argv[1:]:\n"
                    "    path = Path(name)\n"
                    "    if path.exists(): assert not path.read_bytes().startswith(b'host-')\n"
                    "    path.parent.mkdir(parents=True, exist_ok=True)\n"
                    "    path.write_text('guest-only')",
                    *paths,
                ],
                workdir=str(sandbox.path(home)),
            )
            assert result.exit_code == 0, result.stderr
            for name in paths:
                path = legacy_home / name
                assert (srt_home / name).read_text() == "host-srt"
                assert (sandbox.host_home / name).read_text() == "guest-only"
                assert path.read_text() == "host-after-update"
                path.write_text("host-before-install")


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
    pool = HabitatPool(
        name="default",
        config=SbxHabitatConfig(image=image),
        nerve=Nerve(),
        workspaces=workspaces,
        volumes=workspaces.volumes,
    )
    scope = InvocationScope(user_id=owner.id, conversation_id=uuid7())
    sandbox = pool.residence(scope).habitat
    assert isinstance(sandbox, SbxHabitat)
    try:
        async with (
            workspaces.open(await a_thread("theirs"), None, other.id) as theirs,
            workspaces.open(
                await a_thread(),
                None,
                owner.id,
                habitat=pool.type,
            ) as workspace,
            pool.enter(scope, uuid7(), *workspace.volumes),
        ):
            environments = workspace.environments
            home = workspace.home
            assert environments is not None
            assert home is not None
            assert home.path == sandbox.host_home
            assert home.path.is_dir()
            await sandbox.control(
                "exec",
                "--workdir",
                str(sandbox.path(workspace.volume)),
                sandbox.id,
                "sh",
                "-c",
                f"printf tree > written.txt && "
                f"printf environments > {quote(str(sandbox.path(environments) / 'written.txt'))}",
            )
            assert (workspace.path / "written.txt").read_text() == "tree"
            assert (environments.path / "written.txt").read_text() == "environments"
            cwd = str(sandbox.path(workspace.volume))
            paths = await sandbox.run(
                [
                    "python",
                    "-c",
                    "import os, sys; from pathlib import Path; "
                    "assert os.getcwd() == sys.argv[1]; "
                    "assert os.readlink('/proc/self/cwd') == sys.argv[1]; "
                    "assert not Path(sys.argv[2]).exists(); "
                    "assert not os.access('/mnt/host' + sys.argv[3], os.R_OK); "
                    "print('\\n'.join(line for line in Path('/proc/self/mountinfo').read_text().splitlines() if ' /volumes' in line))",
                    cwd,
                    str(workspace.path),
                    str(theirs.path),
                ],
                workdir=cwd,
            )
            assert paths.exit_code == 0, paths.stderr
            assert " /volumes " not in paths.stdout
            assert " /volumes/profiles/sbx " in paths.stdout
            assert " /volumes/profiles " not in paths.stdout
            assert " /volumes/home " not in paths.stdout
            assert " /volumes/tree " in paths.stdout
            assert workspace.thread_id is not None
            invocation = Invocation(
                id=uuid7(),
                conversation=Conversation(
                    thread_id=workspace.thread_id, agent_tentacle_id="codex"
                ),
                workspace=Workspace.from_volumes(workspace, sandbox),
            )
            config = CodexConfig(
                codex_bin="/usr/local/bin/codex",
                cwd=cwd,
                config_overrides=DRIVEN_CONFIG_OVERRIDES,
                env={**invocation.environment, "CODEX_HOME": ""},
            )
            async with SharedCodex(
                config, AsyncMock(), instrument=False, habitat=sandbox
            ) as client:
                started = await client._client.thread_start(
                    ThreadStartParams(cwd=cwd, ephemeral=True)
                )
                assert started.thread.cwd.root == cwd
                for directory in (".codex", ".agents"):
                    (workspace.path / directory).mkdir(exist_ok=True)
                protected = await client._client.request(
                    "command/exec",
                    {
                        "command": [
                            "sh",
                            "-c",
                            "touch allowed.txt && "
                            "for path in .git .codex/probe .agents/probe; do "
                            'if touch "$path"; then exit 1; fi; done',
                        ],
                        "cwd": cwd,
                        "permissionProfile": WORKSPACE_PROFILE_NAME,
                    },
                    response_model=CommandExecResponse,
                )
                assert protected.exit_code == 0, protected.stderr
                assert (workspace.path / "allowed.txt").exists()
                skills = await client._client.request(
                    "skills/list",
                    {"cwds": [cwd], "forceReload": True},
                    response_model=SkillsListResponse,
                )
                [entry] = skills.data
                assert not entry.errors
                assert entry.skills
                skill_paths = [skill.path.root for skill in entry.skills]
                readable = await sandbox.run(
                    [
                        "python",
                        "-c",
                        "import sys; from pathlib import Path; [Path(path).read_bytes() for path in sys.argv[1:]]",
                        *skill_paths,
                    ],
                    workdir=cwd,
                )
                assert readable.exit_code == 0, readable.stderr
                assert str(sandbox.host_path) not in "\n".join(skill_paths)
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
                f"test -e {quote(str(home.path))} || "
                f"test -e {quote(str(theirs.path))} || printf hidden",
            )
            assert hidden == b"hidden"
    finally:
        for state in pool.residences.values():
            backend = state.habitat
            if isinstance(backend, SbxHabitat) and backend.managed:
                sbx_cleanup.push_async_callback(remove_sandbox, backend)
        sbx_cleanup.push_async_callback(pool.close)
