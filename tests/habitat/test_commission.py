"""Commissioned runs own cancellation independently of stream observers."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
from unittest.mock import Mock

import pytest
from openai_codex.models import Notification
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate.habitat import HabitatError
from octomate.managers import gateway
from octomate.managers.gateway import GatewayRefusal
from tentacles.codex import pool as codex_pool
from tentacles.inkling import InklingTentacle
from tests.agent.codex.test_command_execution import turn_started
from tests.agent.codex.test_tentacle import (
    FakeCodex,
    FakeTurn,
    _tentacle,
    reset_fake_codex,
    text_script,
)
from tests.agent.codex.test_tentacle import (
    fake_thread_handle as fake_thread_handle,
)
from tests.agent.codex.test_tentacle import (
    native_thread_handles as native_thread_handles,
)
from tests.agent.inkling.test_mcp import a_turn
from tests.support.agents import inkling_config
from tests.support.managers import FakeConversationManager, RecordingWorkspaceManager
from tests.tools.test_commission import _gate


@pytest.mark.parametrize(
    "failure", [RuntimeError("child failed"), TimeoutError("provider timeout")]
)
async def test_failed_child_keeps_its_parent_and_tool_call_links(
    in_memory_engine: AsyncEngine,
    failure: RuntimeError | TimeoutError,
) -> None:
    host, gate = await a_turn()

    async def respond(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str]:
        yield "Partial child report"
        raise failure

    child = InklingTentacle(
        "helper",
        host,
        config=inkling_config("scripted", gateway=False),
        models={"scripted": FunctionModel(stream_function=respond)},
        deps=host.managers,
    )
    host.connect(child)
    gate.agents = {child.id: child}
    assert gate.thread_id is not None
    conversation = await host.conversations.ensure(
        gate.thread_id,
        agent_tentacle_id=child.id,
        subagent_id="worker",
        parent_conversation_id=gate.conversation_id,
    )
    with pytest.raises(type(failure), match=str(failure)):
        await gate.run_accomplice(
            conversations=host.conversations,
            parent_run_id="parent-run",
            parent_tool_call_id="child-call",
            child=conversation,
            run_name="commission",
            prompt="work",
            model="scripted",
            effort=None,
        )
    stored = await host.conversations.get(conversation.id)
    [run] = stored.runs
    assert run.messages
    assert run.parent_run_id == "parent-run"
    assert run.parent_tool_call_id == "child-call"


@pytest.mark.parametrize("ending", ["timeout", "cancel", "stop-failure"])
async def test_commission_stops_a_child_that_survives_observer_cancellation(
    monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex([])
    conversations = FakeConversationManager()
    child = _tentacle(conversations)
    child.deps = replace(child.deps, workspaces=RecordingWorkspaceManager())
    child.deps.workspaces.habitats = child.deps.habitats
    child.octomate.invocations.workspaces = child.deps.workspaces
    child.octomate.connect(child)
    gate, _, _, context = await _gate(
        agents={child.id: child}, conversations=conversations
    )
    assert gate.thread_id is not None
    conversation = await conversations.ensure(
        gate.thread_id, agent_tentacle_id=child.id, subagent_id="worker"
    )
    ready, finish = asyncio.Event(), asyncio.Event()

    async def notifications(turn: FakeTurn) -> AsyncIterator[Notification]:
        yield turn_started(turn)
        ready.set()
        await finish.wait()
        for event in text_script("partial report", thread_id="thread-new"):
            yield event

    async def interrupt(turn: FakeTurn) -> None:
        turn.interrupted = True
        finish.set()
        if ending == "stop-failure":
            raise TimeoutError("stop acknowledgement lost")

    monkeypatch.setattr(FakeTurn, "stream", notifications)
    monkeypatch.setattr(FakeTurn, "interrupt", interrupt)
    deadline = asyncio.timeout(None)
    gateway_asyncio = Mock(wraps=asyncio)
    gateway_asyncio.timeout.return_value = deadline
    monkeypatch.setattr(gateway, "asyncio", gateway_asyncio)
    async with child:
        task = asyncio.create_task(
            gate.run_accomplice(
                conversations=conversations,
                parent_run_id=context["parent_run_id"],
                parent_tool_call_id=context["parent_tool_call_id"],
                child=conversation,
                run_name="commission",
                prompt="work",
                model=None,
                effort=None,
            )
        )
        starting = asyncio.create_task(ready.wait())
        try:
            done, _ = await asyncio.wait(
                {starting, task}, timeout=5, return_when=asyncio.FIRST_COMPLETED
            )
            if task in done:
                await task
            assert starting in done
            if ending == "cancel":
                task.cancel()
            else:
                deadline.reschedule(asyncio.get_running_loop().time())
            done, _ = await asyncio.wait({task}, timeout=3)
            assert task in done, "The child kept running after its commission ended"
            with pytest.raises(
                {
                    "timeout": GatewayRefusal,
                    "cancel": asyncio.CancelledError,
                    "stop-failure": HabitatError,
                }[ending]
            ):
                await task
            assert FakeCodex.turns[0].interrupted
            [run] = conversation.runs
            assert run.parent_run_id == context["parent_run_id"]
            assert run.parent_tool_call_id == context["parent_tool_call_id"]
            assert gate.invocations is not None
            assert not gate.invocations.interruptions
            assert not child.driven_sessions
            assert not child.run_tasks
        finally:
            finish.set()
            starting.cancel()
            await asyncio.gather(starting, return_exceptions=True)
            await asyncio.gather(task, return_exceptions=True)
