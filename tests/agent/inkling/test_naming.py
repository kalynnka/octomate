"""Session naming through real Inkling turns and disposable Arcanus persistence."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from pydantic_ai import AgentRunResultEvent
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.tools import DeferredToolRequests, DeferredToolResults
from pydantic_ai_harness.step_persistence.conversations import conversation_text

from octomate import Octomate
from octomate.schemas.conversation import ChannelAddress, ChatType
from tentacles.inkling import InklingTentacle
from tentacles.inkling import base as inkling_base
from tentacles.inkling.capabilities.ask import AskCapability
from tentacles.inkling.naming import SessionName
from tests.support.agents import inkling_config
from tests.support.invocations import invocation_for
from tests.support.managers import a_conversation_manager
from tests.support.users import a_user

pytestmark = pytest.mark.usefixtures("in_memory_engine")

ADDRESS = ChannelAddress(
    channel_tentacle_id="test", chat_type="thread", chat_id="chat", user_id="test"
)


def test_session_title_removes_controls_and_collapses_lines() -> None:
    assert (
        SessionName(title="  Fix\x00 gateway\n\t routing  ").title
        == "Fix gateway routing"
    )


@pytest.mark.parametrize("title", ["\x00\n\t", "x" * 101])
def test_session_title_rejects_empty_or_oversized_output(title: str) -> None:
    with pytest.raises(ValidationError):
        SessionName(title=title)


@pytest.fixture(autouse=True)
def inkling_session_names() -> None:
    """Override the suite's isolation fixture: these tests run session naming."""


@pytest.fixture
def naming_requests() -> list[str]:
    return []


@pytest.fixture
def naming_model(naming_requests: list[str]) -> FunctionModel:
    def name(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        assert not info.function_tools
        assert info.model_settings is not None
        assert info.model_settings.get("max_tokens") == 250
        naming_requests.append(conversation_text(messages))
        title = (
            "Plan gateway MCP exposure"
            if len(naming_requests) == 1
            else "Fix session naming updates"
        )
        return ModelResponse(
            parts=[ToolCallPart(info.output_tools[0].name, {"title": title})]
        )

    async def reply(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
        if info.output_tools:
            yield {
                0: DeltaToolCall(
                    name=info.output_tools[0].name,
                    json_args=json.dumps(
                        {
                            "response": [
                                {
                                    "type": "markdown",
                                    "data": {"text": "Expose MCP tools."},
                                }
                            ]
                        }
                    ),
                )
            }
            return
        yield "Expose MCP tools."

    return FunctionModel(function=name, stream_function=reply)


@pytest.mark.parametrize("subthread", [False, True])
@pytest.mark.parametrize("chat_type", ["group", "dm"])
async def test_group_naming_only_runs_inside_a_work_subthread(
    naming_model: FunctionModel,
    naming_requests: list[str],
    subthread: bool,
    chat_type: ChatType,
) -> None:
    octomate = Octomate()
    tentacle = InklingTentacle(
        "inkling",
        octomate,
        config=inkling_config("test"),
        models={"test": naming_model},
        deps=octomate.managers,
    )
    address = ChannelAddress("test", chat_type, "room", "test")
    owner = await a_user("test")
    group = await octomate.threads.ensure(address, owner_id=owner.id)
    thread = await octomate.threads.open_sub_thread(group) if subthread else group
    async with invocation_for(
        tentacle, conversation_address=address, thread_id=thread.id, owner_id=owner.id
    ) as invocation:
        await tentacle.run(
            "Investigate the gateway",
            conversation_address=address,
            invocation=invocation,
            output_type=str,
        )
    assert len(naming_requests) == int(subthread)
    saved = await octomate.threads.get(group.id)
    assert saved is not None
    assert saved.title is None
    conversation = await octomate.conversations.ensure(
        thread.id, agent_tentacle_id="inkling"
    )
    assert conversation.name == ("Plan gateway MCP exposure" if subthread else None)


async def test_new_prompts_name_and_revise_the_session_and_thread(
    naming_model: FunctionModel, naming_requests: list[str]
) -> None:
    octomate = Octomate()
    tentacle = InklingTentacle(
        "inkling",
        octomate,
        config=inkling_config("test"),
        models={"test": naming_model},
        deps=octomate.managers,
    )
    thread_id = (await tentacle.deps.threads.ensure(ADDRESS)).id

    async with invocation_for(
        tentacle, conversation_address=ADDRESS, thread_id=thread_id
    ) as invocation:
        first = await tentacle.run(
            "Investigate the gateway",
            conversation_address=ADDRESS,
            invocation=invocation,
            output_type=str,
        )
    conversation = await octomate.conversations.ensure(
        thread_id, agent_tentacle_id="inkling"
    )
    assert conversation.name == "Plan gateway MCP exposure"
    thread = await octomate.threads.get(thread_id)
    assert thread is not None
    assert thread.title == conversation.name
    assert "user: Investigate the gateway" in naming_requests[0]
    assert "assistant: Expose MCP tools." not in naming_requests[0]
    assert len(conversation.runs) == 1
    assert conversation_text(
        await a_conversation_manager().history(conversation.id)
    ) == conversation_text(first.all_messages())

    async with invocation_for(
        tentacle, conversation_address=ADDRESS, thread_id=thread_id
    ) as invocation:
        await tentacle.run(
            "Old context " * 300 + "Now fix session naming",
            conversation_address=ADDRESS,
            invocation=invocation,
            output_type=str,
        )
    revised = await octomate.conversations.get(conversation.id)
    thread = await octomate.threads.get(thread_id)
    assert revised.name == "Fix session naming updates"
    assert thread is not None
    assert thread.title == revised.name
    assert len(naming_requests) == 2
    assert "Previous title: Plan gateway MCP exposure" in naming_requests[1]
    assert "Now fix session naming" in naming_requests[1]
    assert len(naming_requests[1].split("Current conversation tail:\n", 1)[1]) == 2400
    assert len(revised.runs) == 2


@pytest.mark.parametrize("configured", [True, False])
async def test_naming_model_override_and_active_model_default(
    naming_model: FunctionModel, naming_requests: list[str], configured: bool
) -> None:
    octomate = Octomate()
    tentacle = InklingTentacle(
        "inkling",
        octomate,
        config=inkling_config("default"),
        models={"default": TestModel()},
        naming_model=naming_model if configured else None,
        deps=octomate.managers,
    )
    async with invocation_for(
        tentacle,
        conversation_address=ADDRESS,
        thread_id=(await tentacle.deps.threads.ensure(ADDRESS)).id,
    ) as invocation:
        await tentacle.run(
            "Investigate this",
            conversation_address=ADDRESS,
            invocation=replace(
                invocation, model=TestModel() if configured else naming_model
            ),
            output_type=str,
        )
    assert len(naming_requests) == 1
    assert "user: Investigate this" in naming_requests[0]


async def test_naming_and_foreground_stream_run_concurrently(
    naming_model: FunctionModel, naming_requests: list[str]
) -> None:
    naming_started = asyncio.Event()
    agent_started = asyncio.Event()
    reply_delivered = asyncio.Event()
    finish_naming = asyncio.Event()

    async def name(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        naming_requests.append(conversation_text(messages))
        naming_started.set()
        await agent_started.wait()
        await finish_naming.wait()
        return ModelResponse(
            parts=[ToolCallPart(info.output_tools[0].name, {"title": "Gateway plan"})]
        )

    async def reply(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str]:
        agent_started.set()
        await naming_started.wait()
        yield "The new reply."

    octomate = Octomate()
    tentacle = InklingTentacle(
        "inkling",
        octomate,
        config=inkling_config("default"),
        models={"default": naming_model},
        deps=octomate.managers,
    )
    thread_id = (await tentacle.deps.threads.ensure(ADDRESS)).id
    async with invocation_for(
        tentacle, conversation_address=ADDRESS, thread_id=thread_id
    ) as invocation:
        await tentacle.run(
            "Prior question",
            conversation_address=ADDRESS,
            invocation=invocation,
            output_type=str,
        )
    naming_requests.clear()
    tentacle.naming_model = FunctionModel(function=name)

    async def consume() -> None:
        async with (
            invocation_for(
                tentacle, conversation_address=ADDRESS, thread_id=thread_id
            ) as invocation,
            tentacle.run_stream_events(
                "New question",
                conversation_address=ADDRESS,
                invocation=replace(
                    invocation, model=FunctionModel(stream_function=reply)
                ),
                output_type=str,
            ) as stream,
        ):
            async for event in stream:
                if isinstance(event, AgentRunResultEvent):
                    reply_delivered.set()

    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        task = tasks.create_task(consume())
        await reply_delivered.wait()
        assert not task.done()
        assert "user: Prior question" in naming_requests[0]
        assert "assistant: Expose MCP tools." in naming_requests[0]
        assert "user: New question" in naming_requests[0]
        assert "The new reply." not in naming_requests[0]
        finish_naming.set()

    thread = await octomate.threads.get(thread_id)
    assert thread is not None
    assert thread.title == "Gateway plan"


async def test_child_name_does_not_replace_the_parent_thread_title(
    naming_model: FunctionModel,
) -> None:
    octomate = Octomate()
    tentacle = InklingTentacle(
        "inkling",
        octomate,
        config=inkling_config("test"),
        models={"test": naming_model},
        deps=octomate.managers,
    )
    thread_id = (await tentacle.deps.threads.ensure(ADDRESS)).id
    parent = await octomate.conversations.ensure(thread_id, agent_tentacle_id="inkling")
    child = await octomate.conversations.ensure(
        thread_id,
        agent_tentacle_id="inkling",
        subagent_id="research",
        parent_conversation_id=parent.id,
    )
    thread = await octomate.threads.get(thread_id)
    assert thread is not None
    await octomate.threads.rename(thread, "Parent work")
    async with invocation_for(
        tentacle,
        conversation_address=ADDRESS,
        thread_id=thread_id,
        conversation_id=child.id,
    ) as invocation:
        await tentacle.subagent_run(
            "Investigate the gateway",
            conversation_address=ADDRESS,
            invocation=invocation,
        )
    named = await octomate.conversations.get(child.id)
    assert named.name == "Plan gateway MCP exposure"
    thread = await octomate.threads.get(thread_id)
    assert thread is not None
    assert thread.title == "Parent work"


@pytest.mark.parametrize("error", [RuntimeError("provider failed"), TimeoutError()])
async def test_naming_failure_preserves_the_reply_and_existing_name(
    naming_model: FunctionModel, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    octomate = Octomate()
    tentacle = InklingTentacle(
        "inkling",
        octomate,
        config=inkling_config("test"),
        models={"test": naming_model},
        deps=octomate.managers,
    )
    thread_id = (await tentacle.deps.threads.ensure(ADDRESS)).id
    conversation = await octomate.conversations.ensure(
        thread_id, agent_tentacle_id="inkling"
    )
    await octomate.conversations.set_name(conversation, "Existing name")
    monkeypatch.setattr(inkling_base, "generate_name", AsyncMock(side_effect=error))
    async with invocation_for(
        tentacle, conversation_address=ADDRESS, thread_id=thread_id
    ) as invocation:
        result = await tentacle.run(
            "Continue",
            conversation_address=ADDRESS,
            invocation=invocation,
            output_type=str,
        )
    assert result.output == "Expose MCP tools."
    saved = await octomate.conversations.get(conversation.id)
    assert saved.name == "Existing name"
    assert len(saved.runs) == 1


async def test_cancelling_a_run_cleans_up_its_naming_task(
    naming_model: FunctionModel, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def name(*, model: Model | str, prompt: str) -> SessionName:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        raise AssertionError("naming should be cancelled")

    host = Octomate()
    tentacle = InklingTentacle(
        "inkling",
        host,
        config=inkling_config("test"),
        models={"test": naming_model},
        deps=host.managers,
    )
    monkeypatch.setattr(inkling_base, "generate_name", name)

    async def run_task() -> None:
        async with invocation_for(
            tentacle,
            conversation_address=ADDRESS,
            thread_id=(await tentacle.deps.threads.ensure(ADDRESS)).id,
        ) as invocation:
            await tentacle.run(
                "Continue",
                conversation_address=ADDRESS,
                invocation=invocation,
                output_type=str,
            )

    task = asyncio.create_task(run_task())
    async with asyncio.timeout(3):
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert cancelled.is_set()


async def test_a_prompt_names_a_deferred_turn_but_its_resume_does_not(
    naming_model: FunctionModel, naming_requests: list[str]
) -> None:
    host = Octomate()
    tentacle = InklingTentacle(
        "inkling",
        host,
        config=inkling_config("test"),
        models={"test": TestModel(call_tools=["ask_questions"])},
        naming_model=naming_model,
        capabilities=[AskCapability()],
        deps=host.managers,
    )
    thread_id = (await tentacle.deps.threads.ensure(ADDRESS)).id
    async with invocation_for(
        tentacle, conversation_address=ADDRESS, thread_id=thread_id
    ) as invocation:
        result = await tentacle.run(
            "Ask before proceeding",
            conversation_address=ADDRESS,
            invocation=invocation,
        )
    assert isinstance(result.output, DeferredToolRequests)
    assert len(naming_requests) == 1
    async with invocation_for(
        tentacle, conversation_address=ADDRESS, thread_id=thread_id
    ) as invocation:
        await tentacle.run(
            conversation_address=ADDRESS,
            invocation=replace(
                invocation, model=TestModel(call_tools=[], custom_output_text="Done")
            ),
            deferred_tool_results=DeferredToolResults(
                calls={call.tool_call_id: "Proceed" for call in result.output.calls}
            ),
            output_type=str,
        )
    assert len(naming_requests) == 1
