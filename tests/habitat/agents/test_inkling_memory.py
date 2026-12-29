"""Upstream memory tools keep notes in the owner's habitat home volume."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock

import pytest
from pydantic_ai.messages import ModelMessage, ModelMessagesTypeAdapter, ToolReturnPart
from pydantic_ai.models.function import (
    AgentInfo,
    DeltaToolCall,
    DeltaToolCalls,
    FunctionModel,
)
from pydantic_ai.tools import DeferredToolRequests
from pydantic_ai.workspaces import LocalWorkspaceBackend
from pydantic_ai_harness.memory import (
    MemoryConflictError,
    MemoryMutation,
    MemoryOperation,
)
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config.habitat import SbxHabitatConfig
from octomate.habitat import NativeHabitat
from octomate.habitat.sbx import SbxHabitat
from octomate.managers.invocation import Invocation
from octomate.managers.storages import HostStorageManager
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.thread import ThreadKey
from octomate.schemas.volumes import Volume
from octomate.schemas.volumes.storage import HostDirectory
from octomate.schemas.workspaces import Workspace, WorkspaceVolumes
from octomate.tentacles.agent import AgentDeps
from tentacles.inkling import InklingTentacle
from tentacles.inkling.agent import Agent
from tentacles.inkling.base import InklingOutput
from tentacles.inkling.memory import HabitatMemoryStore
from tests.habitat.agents.test_claude import executable as executable
from tests.habitat.test_contracts import IMAGE
from tests.support.agents import inkling_config
from tests.support.managers import a_project
from tests.support.users import a_user


@pytest.mark.parametrize("project", [False, True])
@pytest.mark.parametrize("native", [False, True])
async def test_memory_survives_threads_habitats_and_fresh_stores(
    in_memory_engine: AsyncEngine,
    executable: Path,
    tmp_path: Path,
    project: bool,
    native: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(SbxHabitat, "start", AsyncMock())
    monkeypatch.setattr(
        SbxHabitat, "path", lambda habitat, volume: PurePosixPath(volume.path)
    )
    app = Octomate()
    alice, bob = (await a_user("alice")).id, (await a_user("bob")).id
    captures: list[str] = []
    offered: list[set[str]] = []

    async def respond(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | DeltaToolCalls]:
        captures.append(ModelMessagesTypeAdapter.dump_json(messages).decode())
        offered.append({tool.name for tool in info.function_tools})
        if "remember this" in captures[-1] and not any(
            isinstance(part, ToolReturnPart)
            for message in messages
            for part in message.parts
        ):
            yield {
                0: DeltaToolCall(
                    name="write_memory",
                    json_args='{"content":"prefers violet"}',
                    tool_call_id="memory",
                )
            }
        else:
            yield "done"

    agent: Agent[AgentDeps, InklingOutput] = Agent(
        FunctionModel(stream_function=respond, model_name="scripted"),
        deps_type=AgentDeps,
        output_type=[str, DeferredToolRequests],
    )
    tentacle = InklingTentacle(
        "inkling",
        app,
        config=inkling_config("scripted"),
        agent=agent,
        deps=app.managers,
    )
    for index, owner in enumerate([alice, alice, bob]):
        root = tmp_path / str(owner)
        work = root / f"thread-{index}"
        home = root / "home"
        work.mkdir(parents=True)
        home.mkdir(exist_ok=True)
        habitat = (
            NativeHabitat(mode="native")
            if native
            else SbxHabitat(
                mode="workspace",
                config=SbxHabitatConfig(image=IMAGE, executable=str(executable)),
                user_id=owner,
                host_path=root,
                mounts={
                    "home": PurePosixPath(home),
                    "environments": None,
                    "attachments": None,
                    "tmp": None,
                    "working": {},
                },
                name=f"habitat-{index}",
            )
        )
        thread = await app.threads.ensure(
            ThreadKey(
                channel_tentacle_id="im",
                chat_type="dm",
                chat_id=str(index),
            ),
            owner_id=owner,
        )
        conversation = await app.conversations.ensure(
            thread.id, agent_tentacle_id="inkling"
        )
        invocation = Invocation(
            id=uuid7(),
            permission_mode="default",
            conversation=conversation,
            workspace=Workspace(
                WorkspaceVolumes(
                    thread_id=thread.id,
                    project=a_project(work) if project else None,
                    volume=Volume(owner_id=owner, storage=HostDirectory(work)),
                    home=Volume(owner_id=owner, storage=HostDirectory(home)),
                ),
                habitat,
            ),
        )
        await habitat.prepare(*invocation.workspace.storage.volumes)
        try:
            result = await tentacle.run(
                "remember this" if index == 0 else "what do you remember?",
                invocation=invocation,
                conversation_address=ChannelAddress(
                    channel_tentacle_id="im",
                    chat_type="dm",
                    chat_id=str(index),
                    user_id=str(owner),
                ),
            )
            assert result.output == "done"
        finally:
            await habitat.stop()
        assert {
            "write_memory",
            "read_memory",
            "search_memory",
            "delete_memory",
        } <= offered[-1]
        if index == 1:
            assert "prefers violet" in captures[-1]
        if index == 2:
            assert "prefers violet" not in captures[-1]
        assert not (work / ".inkling").exists()
        if not project:
            assert "write_file" not in offered[-1]
            assert "run_command" not in offered[-1]
    assert (
        tmp_path / str(alice) / "home/.inkling/memory/main/MEMORY.md"
    ).read_text() == "prefers violet\n"


async def test_concurrent_transports_preserve_conflicts_and_replay(
    tmp_path: Path,
) -> None:
    storage = HostStorageManager(root=tmp_path)
    stores = [
        HabitatMemoryStore(
            str(tmp_path / "memory"),
            LocalWorkspaceBackend(str(tmp_path)),
            storage.get(tmp_path / "memory").lock,
        )
        for _ in range(2)
    ]
    operation = MemoryOperation(id="first", fingerprint="violet")
    original = await stores[0].write(
        "main/MEMORY.md", "violet", expected_version=None, operation=operation
    )
    results = await asyncio.gather(
        *(
            store.write("main/MEMORY.md", value, expected_version=original.version)
            for store, value in zip(stores, ["blue", "green"], strict=True)
        ),
        return_exceptions=True,
    )
    assert sum(isinstance(result, MemoryMutation) for result in results) == 1
    assert sum(isinstance(result, MemoryConflictError) for result in results) == 1
    replay = await stores[1].write(
        "main/MEMORY.md", "violet", expected_version=None, operation=operation
    )
    assert replay.replayed
    saved = await stores[0].read("main/MEMORY.md", max_chars=100)
    assert saved is not None
    assert saved.content in {"blue", "green"}


async def test_memory_refuses_paths_and_symlinks_outside_notebook(
    tmp_path: Path,
) -> None:
    store = HabitatMemoryStore(
        str(tmp_path / "memory"),
        LocalWorkspaceBackend(str(tmp_path)),
        HostDirectory(tmp_path / "memory").lock,
    )
    secret = tmp_path / "auth.json"
    secret.write_text("credential")
    (tmp_path / "memory/main").mkdir(parents=True)
    (tmp_path / "memory/main/link.md").symlink_to(secret)
    for path in ["../auth.json", "main/link.md"]:
        with pytest.raises(ValueError, match="memory path"):
            await store.read(path, max_chars=100)
    assert await store.list_paths(limit=10) == ["main/link.md"]
