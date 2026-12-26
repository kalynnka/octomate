"""Installed dependencies survive fresh invocations in the owner's mounted storage."""

from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack
from pathlib import Path, PurePosixPath

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.config.habitat import HabitatConfig, NativeHabitatConfig, SbxHabitatConfig
from octomate.database import async_session
from octomate.habitat.sbx import SbxHabitat
from octomate.managers.habitat import HabitatManager
from octomate.nerve import Nerve
from octomate.schemas.conversation import Conversation
from octomate.schemas.thread import Thread
from octomate.schemas.user import HabitatPreferences
from tests.integration.sbx import remove_sandbox
from tests.support.agents import FakeAgent
from tests.support.managers import a_thread, a_workspace_manager
from tests.support.users import a_user

INSTALL_PACKAGE = """
import pathlib, subprocess, sys, venv, zipfile
root = pathlib.Path(sys.argv[1])
wheel = pathlib.Path('skill_dependency-1.0-py3-none-any.whl')
with zipfile.ZipFile(wheel, 'w') as archive:
    archive.writestr('skill_dependency.py', "def main(): print('installed dependency')\\n")
    archive.writestr('skill_dependency-1.0.dist-info/METADATA',
                    'Metadata-Version: 2.1\\nName: skill-dependency\\nVersion: 1.0\\n')
    archive.writestr('skill_dependency-1.0.dist-info/WHEEL',
                    'Wheel-Version: 1.0\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n')
    archive.writestr('skill_dependency-1.0.dist-info/entry_points.txt',
                    '[console_scripts]\\nskill-proof = skill_dependency:main\\n')
    archive.writestr('skill_dependency-1.0.dist-info/RECORD', '')
venv.create(root, with_pip=True, symlinks=True)
subprocess.run([str(root / 'bin/python'), '-m', 'pip', 'install',
                '--no-index', '--no-deps', '--disable-pip-version-check', str(wheel)],
               check=True)
"""


@pytest.fixture
def environment_config() -> HabitatConfig:
    return NativeHabitatConfig()


@pytest.fixture
async def environment_cleanup() -> AsyncGenerator[AsyncExitStack]:
    async with AsyncExitStack() as cleanup:
        yield cleanup


@pytest.mark.timeout(600)
async def test_installed_package_survives_fresh_sessions_and_is_owner_scoped(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
    environment_config: HabitatConfig,
    environment_cleanup: AsyncExitStack,
) -> None:
    alice, bob = await a_user("alice"), await a_user("bob")
    roots: list[PurePosixPath] = []
    for turn, owner in enumerate((alice, alice, bob)):
        workspaces = a_workspace_manager(root=tmp_path)
        manager = HabitatManager(
            environment_config, Nerve(), workspaces, volumes=workspaces.volumes
        )
        environment_cleanup.push_async_callback(manager.close)
        thread_id = await a_thread(str(turn))
        async with async_session() as session:
            thread = await session.get(Thread, thread_id)
        assert thread is not None
        conversation = Conversation(thread_id=thread_id, agent_tentacle_id="test")
        app = Octomate()
        app.habitats[manager.name] = manager
        async with app.invocations.invoke(
            FakeAgent(id=conversation.agent_tentacle_id, octomate=app),
            preferences={
                "habitat": HabitatPreferences(
                    name=manager.name, mode=manager.config.modes[0]
                )
            },
            owner_id=owner.id,
            thread=thread,
            conversation=conversation,
        ) as invocation:
            habitat = invocation.habitat
            if isinstance(habitat, SbxHabitat):
                environment_cleanup.push_async_callback(remove_sandbox, habitat)
            directory = invocation.habitat.mounts["environments"]
            assert directory is not None
            volume = invocation.workspace.environments
            assert volume is not None
            assert directory == habitat.path(volume)
            assert invocation.habitat.environment["UV_CACHE_DIR"] == str(
                habitat.path(volume) / "uv"
            )
            assert str(directory) in invocation.habitat.environment_instruction
            roots.append(directory)
            package = directory / "skill-python"
            if turn == 0:
                result = await habitat.run(
                    ["python3", "-c", INSTALL_PACKAGE, str(package)],
                    workdir=str(invocation.cwd),
                    env=invocation.habitat.environment,
                )
                assert result.exit_code == 0, result.stderr
            result = await habitat.run(
                [str(package / "bin/skill-proof")],
                workdir=str(invocation.cwd),
                env=invocation.habitat.environment,
            )
            if owner == alice:
                assert result.exit_code == 0, result.stderr
                assert result.stdout.strip() == "installed dependency"
            else:
                assert result.exit_code != 0
        assert not invocation.workspace.path.exists()
        await manager.close()
    assert roots[0] == roots[1]
    assert roots[2] != roots[0] or isinstance(environment_config, SbxHabitatConfig)
