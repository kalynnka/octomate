"""Child commands, stored history and shared leases through the real gateway."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock

import anyio
import pytest
from pydantic_ai.messages import ModelMessage, ToolReturnPart
from pydantic_ai.models.function import (
    AgentInfo,
    DeltaToolCall,
    DeltaToolCalls,
    FunctionModel,
)
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import OctomateConfig
from octomate.config.agents import InklingConfig
from octomate.config.agents.common import AgentHabitatConfig
from octomate.config.habitat import HabitatConfig, NativeHabitatConfig, SbxHabitatConfig
from octomate.config.models import ModelConfig
from octomate.habitat import ManagedHabitat
from octomate.habitat.sbx import SbxHabitat
from octomate.managers.gateway import GatewayRefusal, OctomateSession
from octomate.managers.steps import StepStore
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.habitat import InvocationScope
from octomate.schemas.triage import AgentRoute
from octomate.types.model import ModelMeta
from tentacles.inkling import InklingTentacle
from tests.habitat.agents.test_claude import executable as executable
from tests.habitat.test_contracts import IMAGE
from tests.support.invocations import invocation_for
from tests.support.managers import a_project, a_registry
from tests.support.users import a_user


@pytest.fixture(params=["native", "hosted"])
def commission_config(
    request: pytest.FixtureRequest, executable: Path, monkeypatch: pytest.MonkeyPatch
) -> HabitatConfig:
    if request.param == "native":
        return NativeHabitatConfig()
    monkeypatch.setattr(SbxHabitat, "prepare", AsyncMock())
    monkeypatch.setattr(
        SbxHabitat, "path", lambda habitat, volume: PurePosixPath(volume.path)
    )
    monkeypatch.setattr(SbxHabitat, "control", AsyncMock(return_value=b""))
    return SbxHabitatConfig(image=IMAGE, executable=str(executable))


@pytest.fixture
async def host(
    in_memory_engine: AsyncEngine, commission_config: HabitatConfig
) -> AsyncIterator[Octomate]:
    host = Octomate(
        config=OctomateConfig(
            habitats={"parent": commission_config, "child": commission_config}
        )
    )
    try:
        yield host
    finally:
        await host.habitats.close()


async def wait_for_child(task: asyncio.Task[str], path: Path) -> None:
    async with asyncio.timeout(30):
        while not await anyio.Path(path).exists():
            if task.done():
                await task
                raise AssertionError("Child exited before starting its command")
            await asyncio.sleep(0.02)


@pytest.fixture
def commission_timeout() -> float:
    return 5


@pytest.mark.parametrize("separate", [False, True], ids=["shared", "separate"])
@pytest.mark.parametrize("ending", ["complete", "cancel", "timeout", "failure"])
async def test_child_lifecycle_preserves_peer_and_parentage(
    host: Octomate,
    commission_config: HabitatConfig,
    commission_timeout: float,
    separate: bool,
    ending: str,
) -> None:
    owner = await a_user("commission-owner", profiles={"im": "alice"})
    source = host.volumes.owner_root(owner.id) / "projects" / "source"
    source.mkdir(parents=True)
    project = a_project(source, owner_id=owner.id)
    host.workspaces.projects = await a_registry(project)
    origin = ChannelAddress("im", "thread", "alice", "alice", channel_thread_id="work")
    thread = await host.threads.ensure(origin, project=project, owner_id=owner.id)
    finishing = False

    async def respond(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | DeltaToolCalls]:
        returned = [
            part
            for message in messages
            for part in message.parts
            if isinstance(part, ToolReturnPart)
        ]
        if returned or finishing:
            if ending == "failure" and not finishing:
                raise RuntimeError("child failed after command")
            yield "child report"
            return
        yield {
            0: DeltaToolCall(
                name="run_command",
                tool_call_id="work",
                json_args=json.dumps(
                    {
                        "command": "echo $$ > child.pid; while [ ! -f release ]; do sleep 0.02; done; printf command-completed"
                    }
                ),
            )
        }

    model = FunctionModel(stream_function=respond)
    child_name = "child" if separate else "parent"
    parent = InklingTentacle(
        "parent",
        host,
        config=InklingConfig(
            gateway=False,
            habitat=AgentHabitatConfig(name="parent"),
            models=[ModelConfig(name="scripted")],
        ),
        models={"scripted": model},
        deps=host.managers,
    )
    child = InklingTentacle(
        "child",
        host,
        config=InklingConfig(
            gateway=False,
            habitat=AgentHabitatConfig(name=child_name),
            permission_mode="bypassPermissions",
            models=[ModelConfig(name="scripted")],
        ),
        models={"scripted": model},
        deps=host.managers,
    )
    host.connect(child)
    scope = InvocationScope(user_id=owner.id, conversation_id=uuid7())
    peer_id = uuid7()
    async with (
        invocation_for(
            parent, conversation_address=origin, thread_id=thread.id, owner_id=owner.id
        ) as invocation,
        host.habitats.pool(child_name).enter(scope, peer_id)
        if commission_config.type != "native"
        else nullcontext(),
    ):
        profile = await host.users.profile("im", "alice")
        assert profile is not None
        gate = OctomateSession(
            channel_routes={
                "im": [
                    AgentRoute(
                        agent_id="child",
                        model="scripted",
                        meta=ModelMeta(description="work", efforts=()),
                    )
                ]
            },
            current_agent_id="parent",
            agents={"child": child},
            thread_id=thread.id,
            conversation_id=invocation.conversation.id,
            conversation_address=origin,
            user_profile=profile,
            nerves=host.nerves,
            files=host.files,
            invocations=host.invocations,
            projects=host.projects,
            threads=host.threads,
            users=host.users,
        )
        peer = (
            host.habitats.pool(child_name).residence(scope).habitat
            if commission_config.type != "native"
            else invocation.habitat
        )
        await peer.run(["true"], workdir=str(invocation.cwd))
        task = asyncio.create_task(
            gate.commission(
                conversations=host.conversations,
                parent_id=invocation.conversation.id,
                parent_run_id="parent-run",
                parent_tool_call_id="commission-call",
                commission_timeout=commission_timeout if ending == "timeout" else 60,
                name="worker",
                agent_id="child",
                model="scripted",
                brief="work",
            )
        )
        pid_file = invocation.workspace.storage.path / "child.pid"
        try:
            await wait_for_child(task, pid_file)
            pid = int(pid_file.read_text())
            if isinstance(peer, ManagedHabitat):
                assert peer.user_id == owner.id
                assert (peer.reh is invocation.habitat.reh) is not separate
                assert len(
                    host.habitats.pool(child_name).residence(scope).invocations
                ) == (2 if separate else 3)
            if ending in {"complete", "failure"}:
                (invocation.workspace.storage.path / "release").touch()
            elif ending == "cancel":
                task.cancel()
            with (
                nullcontext()
                if ending == "complete"
                else pytest.raises(
                    {
                        "cancel": asyncio.CancelledError,
                        "timeout": GatewayRefusal,
                        "failure": RuntimeError,
                    }[ending]
                )
            ):
                assert await task == "child report"
            result = await peer.run(
                ["sh", "-c", f"! kill -0 {pid} 2>/dev/null"],
                workdir=str(invocation.cwd),
            )
            assert result.exit_code == 0
            if isinstance(peer, ManagedHabitat):
                assert host.habitats.pool(child_name).residence(scope).invocations == (
                    {peer_id} if separate else {peer_id, invocation.id}
                )
            [saved] = await host.conversations.subagents(invocation.conversation.id)
            stored = await host.conversations.get(saved.id)
            assert stored.runs
            for run in stored.runs:
                assert run.messages
                assert run.parent_run_id == "parent-run"
                assert run.parent_tool_call_id == "commission-call"
                events = await StepStore().list_events(run_id=run.id)
                assert (
                    len(
                        [
                            event
                            for event in events
                            if event.kind
                            in {"run_completed", "run_failed", "run_cancelled"}
                        ]
                    )
                    == 1
                )
            finishing = True
            assert (
                await gate.whisper(
                    conversations=host.conversations,
                    parent_id=invocation.conversation.id,
                    parent_run_id="next-parent",
                    parent_tool_call_id="whisper-call",
                    name="worker",
                    message="continue",
                )
                == "child report"
            )
            resumed = await host.conversations.get(saved.id)
            assert len(resumed.runs) == len(stored.runs) + 1
            assert resumed.runs[-1].parent_run_id == "next-parent"
            result = await parent.run(
                "parent continues",
                conversation_address=origin,
                invocation=replace(invocation, model=model),
            )
            parent_history = await host.conversations.get(invocation.conversation.id)
            [parent_run] = parent_history.runs
            assert parent_run.id == result.run_id
            assert parent_run.parent_run_id is None
            assert parent_run.parent_tool_call_id is None
        finally:
            (invocation.workspace.storage.path / "release").touch()
            await asyncio.gather(task, return_exceptions=True)
    async with host.workspaces.open(thread.id, project, owner.id) as reopened:
        assert (reopened.path / "child.pid").read_text() == f"{pid}\n"
