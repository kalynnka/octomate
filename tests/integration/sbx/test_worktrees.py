"""Retained session checkouts follow their owner across native, SRT and SBX."""

import os
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path
from typing import Literal

import pytest

from octomate import Octomate
from octomate.config.habitat import SbxHabitatConfig, SrtHabitatConfig
from octomate.habitat.sbx import SbxHabitat
from octomate.habitat.srt import SrtHabitat
from octomate.managers.habitat import HabitatPool
from octomate.schemas.conversation import Conversation
from octomate.schemas.habitat import InvocationScope
from octomate.schemas.project import Project
from octomate.schemas.thread import Thread
from octomate.schemas.user import HabitatPreferences
from tests.integration.sbx import remove_sandbox
from tests.support.agents import FakeAgent
from tests.workspaces.test_worktree_preparation import git
from tests.workspaces.test_worktree_sessions import project_session as project_session


@pytest.mark.timeout(600)
@pytest.mark.parametrize("provider", ["srt", "sbx"])
async def test_worktree_continues_across_habitats(
    project_session: tuple[Octomate, Thread, list[Project]],
    sbx_cleanup: AsyncExitStack,
    monkeypatch: pytest.MonkeyPatch,
    provider: Literal["srt", "sbx"],
) -> None:
    app, thread, projects = project_session
    owner = projects[0].owner_id
    conversation = Conversation(thread_id=thread.id, agent_tentacle_id="test")
    native = app.habitats.pool("native")
    managed: HabitatPool
    if provider == "srt":
        executable = os.environ.get("SRT_TEST_EXECUTABLE")
        directory = os.environ.get("SRT_TEST_REH")
        if not executable or not directory:
            pytest.fail(
                "Set SRT_TEST_EXECUTABLE and SRT_TEST_REH for habitat switching"
            )
        git_directory = os.environ.get("WORKTREE_TEST_GIT_DIR")
        config = SrtHabitatConfig(
            executable=executable,
            reh_dir=Path(directory),
            read_paths=[Path(git_directory)] if git_directory else [],
        )
        if git_directory:
            environment = SrtHabitat.environment

            def test_environment(habitat: SrtHabitat) -> dict[str, str]:
                result = environment.__get__(habitat)
                result["PATH"] = f"{git_directory}:{result['PATH']}"
                return result

            monkeypatch.setattr(SrtHabitat, "environment", property(test_environment))
        managed = replace(native, name="default", config=config)
        app.habitats.pools[managed.name] = managed
    else:
        image = os.environ.get("SBX_TEST_IMAGE")
        if not image:
            pytest.fail("Set SBX_TEST_IMAGE for habitat switching")
        managed = replace(native, name="default", config=SbxHabitatConfig(image=image))
        app.habitats.pools[managed.name] = managed
        sandbox = managed.residence(
            InvocationScope(user_id=owner, conversation_id=conversation.id),
        ).habitat
        assert isinstance(sandbox, SbxHabitat)
        sbx_cleanup.push_async_callback(remove_sandbox, sandbox)
    sbx_cleanup.push_async_callback(app.habitats.close)
    identities = []
    for turn, current in enumerate((native, managed, native)):
        async with app.invocations.invoke(
            FakeAgent(id=conversation.agent_tentacle_id, octomate=app),
            preferences={
                "habitat": HabitatPreferences(
                    name=current.name, mode=current.config.modes[0]
                )
            },
            owner_id=owner,
            thread=thread,
            conversation=conversation,
        ) as invocation:
            volumes = [
                invocation.volume,
                *invocation.workspace.storage.additional_volumes,
            ]
            identities.append([volume.id for volume in volumes])
            for directory in (invocation.cwd, *invocation.additional_dirs):
                habitat = invocation.habitat
                if turn == 0:
                    result = await habitat.run(
                        ["touch", "unfinished"], workdir=str(directory)
                    )
                    assert result.exit_code == 0, result.stderr
                assert (
                    await git(habitat, directory, "status", "--porcelain")
                    == "?? unfinished"
                )
                await git(habitat, directory, "add", "unfinished")
                await git(habitat, directory, "reset", "--", "unfinished")
            if isinstance(invocation.habitat, SrtHabitat):
                async with invocation.habitat.scope(Path(invocation.cwd)) as scoped:
                    await git(scoped, invocation.cwd, "add", "unfinished")
                    await git(scoped, invocation.cwd, "reset", "--", "unfinished")
                    main = await scoped.run(
                        ["cat", str(projects[0].root / "tracked")],
                        workdir=str(invocation.cwd),
                    )
                    assert main.exit_code == 0, main.stderr
                    assert main.stdout == projects[0].name
                    denied = await scoped.run(
                        ["cat", str(projects[1].root / "tracked")],
                        workdir=str(invocation.cwd),
                    )
                    assert denied.exit_code != 0
    assert all(identity == identities[0] for identity in identities)
