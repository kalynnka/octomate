"""A live action reply never starts another agent run."""

import asyncio
from collections.abc import AsyncGenerator
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from pydantic import UUID7
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.tools import DeferredToolRequests
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.config.agents import ClaudeCodeConfig, CodexConfig, DeepseekConfig
from octomate.events import ActionBatchEvent, RunErrorEvent
from octomate.nerve import ChannelTopic, ThreadTopic
from octomate.reflex.graph import driven_reflex_graph
from octomate.reflex.suspender import ReflexSuspender
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.thread import ThreadKey
from octomate.schemas.user import UserProfile
from octomate.signals import DeferredActionBatchResponse
from octomate.tentacles.claude import ClaudeTentacle
from octomate.tentacles.codex import CodexTentacle
from octomate.tentacles.codex.base import CodexBridgeContext
from octomate.tentacles.deepseek import DeepseekTentacle
from octomate.tentacles.deepseek.base import DeepseekBridgeContext
from octomate.tentacles.deferred import Interjections
from octomate.types.deferred import DeferredResponseMode
from tests.support.agents import FakeAgent
from tests.support.channels import FakeChannelTentacle
from tests.support.managers import a_thread
from tests.support.nerve import awake_on, kick_and_wait, listening, publish_signal

type LiveAgent = ClaudeTentacle | CodexTentacle | DeepseekTentacle

ADDRESS = ChannelAddress(
    channel_tentacle_id="im", chat_type="dm", chat_id="alice", user_id="alice"
)


@pytest.fixture(params=["claude", "codex", "deepseek"])
async def live_agent(
    request: pytest.FixtureRequest, in_memory_engine: AsyncEngine
) -> AsyncGenerator[tuple[LiveAgent, Conversation]]:
    app = Octomate(tentacles={"im": FakeChannelTentacle()})
    if request.param == "claude":
        agent = ClaudeTentacle(
            app,
            auth=app.auth,
            habitats=app.habitats["native"],
            config=ClaudeCodeConfig(),
            commands=app.commands,
            projects=app.projects,
            threads=app.threads,
            files=app.files,
            conversations=app.conversations,
            deferred_actions=app.deferred_actions,
            workspaces=app.workspaces,
            users=app.users,
            bearers=app.bearers,
            mcp=app.mcp,
        )
    elif request.param == "codex":
        agent = CodexTentacle(
            app,
            habitats=app.habitats["native"],
            config=CodexConfig(),
            commands=app.commands,
            projects=app.projects,
            threads=app.threads,
            files=app.files,
            conversations=app.conversations,
            deferred_actions=app.deferred_actions,
            workspaces=app.workspaces,
            users=app.users,
            bearers=app.bearers,
            auth=app.auth,
            gateway_manager=app.gateway,
        )
    else:
        agent = DeepseekTentacle(
            app,
            auth=app.auth,
            habitats=app.habitats["native"],
            config=DeepseekConfig(),
        )
    app.connect(agent)
    conversation = await app.conversations.ensure(
        await a_thread(), agent_tentacle_id=agent.id
    )
    async with listening(app):
        yield agent, conversation


def a_suspender(agent: LiveAgent, conversation: Conversation) -> ReflexSuspender:
    """The graph's suspender for a live run."""
    app = agent.octomate
    return ReflexSuspender(
        action_manager=app.deferred_actions,
        conversation_manager=app.conversations,
        agent_tentacle_id=agent.id,
        run_name="react",
        source_address=ADDRESS,
        target_address=ADDRESS,
        target_mode="main",
        decision=None,
        thread_id=conversation.thread_id,
    )


async def ask(
    agent: LiveAgent, conversation: Conversation
) -> tuple[ActionBatchEvent, DeferredActionBatchResponse | None]:
    requests = DeferredToolRequests(
        approvals=[ToolCallPart("shell", {"cmd": "pwd"}, "call-1")]
    )
    suspender = a_suspender(agent, conversation)
    if isinstance(agent, ClaudeTentacle):
        return await agent._await_human(
            requests, suspender=suspender, interjections=Interjections()
        )
    if isinstance(agent, CodexTentacle):
        return await agent._await_human(
            context=CodexBridgeContext(
                conversation=conversation,
                session_allowed=set(),
                suspender=suspender,
                interjections=Interjections(),
            ),
            requests=requests,
        )
    return await agent._await_human(
        context=DeepseekBridgeContext(
            conversation=conversation,
            session_allowed=set(),
            interactive=True,
            suspender=suspender,
            frames=asyncio.Queue(),
        ),
        requests=requests,
    )


@pytest.fixture
def put_up(monkeypatch: pytest.MonkeyPatch) -> asyncio.Queue[ActionBatchEvent]:
    """Each batch a live run pauses on, once it is kept and its waiter is
    listening: the moment a channel drawing the run could put its cards up."""
    batches: asyncio.Queue[ActionBatchEvent] = asyncio.Queue()
    pause = ReflexSuspender.pause

    async def paused(
        suspender: ReflexSuspender, requests: DeferredToolRequests, *, batch_id: UUID7
    ) -> ActionBatchEvent:
        batch = await pause(suspender, requests, batch_id=batch_id)
        batches.put_nowait(batch)
        return batch

    monkeypatch.setattr(ReflexSuspender, "pause", paused)
    return batches


async def test_a_reply_reaches_the_live_request(
    live_agent: tuple[LiveAgent, Conversation],
    put_up: asyncio.Queue[ActionBatchEvent],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent, conversation = live_agent
    app = agent.octomate
    run = AsyncMock(side_effect=AssertionError("A live reply must not start a run"))
    monkeypatch.setattr(driven_reflex_graph, "run", run)

    async with asyncio.TaskGroup() as tasks:
        asking = tasks.create_task(ask(agent, conversation))
        batch = await put_up.get()
        [approval] = batch.approvals
        await publish_signal(
            app,
            DeferredActionBatchResponse(
                batch_id=UUID(batch.batch_id), approvals={approval.id: True}
            ),
        )
    _, response = asking.result()

    assert response is not None
    stored = await app.deferred_actions.get_batch(UUID(batch.batch_id))
    assert batch.response_mode == "live"
    assert batch.blocks_run is True
    assert stored.response_mode == "live"
    assert stored.status == "resolved"
    assert not agent.pendings
    run.assert_not_awaited()


async def test_pending_batches_accept_replies_in_reverse_order(
    live_agent: tuple[LiveAgent, Conversation],
    put_up: asyncio.Queue[ActionBatchEvent],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent, conversation = live_agent
    app = agent.octomate
    run = AsyncMock(side_effect=AssertionError("A live reply must not start a run"))
    monkeypatch.setattr(driven_reflex_graph, "run", run)

    async with asyncio.TaskGroup() as tasks:
        calls = [tasks.create_task(ask(agent, conversation)) for _ in range(2)]
        batches = [await put_up.get(), await put_up.get()]
        for batch, approved in zip(reversed(batches), [True, False], strict=True):
            [approval] = batch.approvals
            await publish_signal(
                app,
                DeferredActionBatchResponse(
                    batch_id=UUID(batch.batch_id), approvals={approval.id: approved}
                ),
            )

    replies = {
        batch.batch_id: response
        for batch, response in [call.result() for call in calls]
    }
    for batch, approved in zip(batches, [False, True], strict=True):
        response = replies[batch.batch_id]
        assert response is not None
        assert response.approvals == {batch.approvals[0].id: approved}
    assert not agent.pendings
    run.assert_not_awaited()


async def test_a_pause_that_fails_removes_the_waiter(
    live_agent: tuple[LiveAgent, Conversation], monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, conversation = live_agent
    monkeypatch.setattr(
        ReflexSuspender,
        "pause",
        AsyncMock(side_effect=RuntimeError("the batch could not be kept")),
    )
    with pytest.raises(RuntimeError, match="the batch could not be kept"):
        await ask(agent, conversation)
    assert not agent.pendings


@pytest.mark.parametrize("response_mode", ["live", "resume"])
async def test_missing_waiter_does_not_determine_response_routing(
    response_mode: DeferredResponseMode,
    in_memory_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = Octomate()
    await app.users.ensure_profile("im", UserProfile(channel_user_id="alice"))
    agent = CodexTentacle(
        app,
        habitats=app.habitats["native"],
        config=CodexConfig(),
        commands=app.commands,
        projects=app.projects,
        threads=app.threads,
        files=app.files,
        conversations=app.conversations,
        deferred_actions=app.deferred_actions,
        workspaces=app.workspaces,
        users=app.users,
        bearers=app.bearers,
        auth=app.auth,
        gateway_manager=app.gateway,
    )
    app.connect(agent)
    conversation = await app.conversations.ensure(
        await a_thread(), agent_tentacle_id=agent.id
    )
    batch = await app.deferred_actions.create_batch(
        conversation=conversation,
        agent_tentacle_id=agent.id,
        response_mode=response_mode,
        run_name="react",
        source_address=ADDRESS,
        target_address=ADDRESS,
        target_mode="main",
        decision=None,
        requests=DeferredToolRequests(),
    )
    run = AsyncMock()
    monkeypatch.setattr(driven_reflex_graph, "run", run)
    response = DeferredActionBatchResponse(batch_id=batch.id)
    if response_mode == "live":
        async with (
            listening(app),
            app.nerves.events.subscribe(
                ThreadTopic(ThreadKey.model_validate(ADDRESS))
            ) as events,
            app.nerves.events.subscribe(
                ThreadTopic(ThreadKey.model_validate(ADDRESS))
            ) as other_events,
            app.nerves.events.subscribe(
                ChannelTopic(ADDRESS.channel_tentacle_id)
            ) as channel_events,
        ):
            await publish_signal(app, response)
            impulse = await events.receive()
            assert await other_events.receive() == impulse
            assert await channel_events.receive() == impulse
            assert impulse.address == ADDRESS
            assert impulse.origin == ThreadKey.model_validate(ADDRESS)
            error = impulse.event
        assert isinstance(error, RunErrorEvent)
        assert error.message == "This live request is no longer awaiting a response"
        async with listening(app):
            await publish_signal(app, response)
        run.assert_not_awaited()
    else:
        await kick_and_wait(app, response)
        run.assert_awaited_once()


async def test_an_answer_that_finds_its_thread_busy_waits_out_the_turn(
    in_memory_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lark and Discord settle a card before its answer is kicked, so an answer
    that finds its thread busy is not refused: it resumes its run once the turn
    running there ends."""
    app = Octomate()
    await app.users.ensure_profile("im", UserProfile(channel_user_id="alice"))
    app.connect(FakeAgent(id="codex"))
    conversation = await app.conversations.ensure(
        await a_thread(), agent_tentacle_id="codex"
    )
    batch = await app.deferred_actions.create_batch(
        conversation=conversation,
        agent_tentacle_id="codex",
        response_mode="resume",
        run_name="react",
        source_address=ADDRESS,
        target_address=ADDRESS,
        target_mode="main",
        decision=None,
        requests=DeferredToolRequests(),
    )
    run = AsyncMock()
    monkeypatch.setattr(driven_reflex_graph, "run", run)
    delivered = asyncio.Event()
    get_batch = app.deferred_actions.get_batch

    async def getting_batch(batch_id: UUID7):
        result = await get_batch(batch_id)
        delivered.set()
        return result

    monkeypatch.setattr(app.deferred_actions, "get_batch", getting_batch)

    async with awake_on(app, ADDRESS):
        answering = asyncio.create_task(
            kick_and_wait(app, DeferredActionBatchResponse(batch_id=batch.id))
        )
        await delivered.wait()
        assert not answering.done()
        run.assert_not_awaited()
    await answering
    run.assert_awaited_once()


async def test_async_question_does_not_block_its_live_run(
    live_agent: tuple[LiveAgent, Conversation],
) -> None:
    agent, conversation = live_agent
    suspender = a_suspender(agent, conversation)
    event = await suspender.request(
        DeferredToolRequests(
            calls=[
                ToolCallPart(
                    "ask_questions",
                    {"questions": [{"question": "Which option?"}]},
                    "question-1",
                )
            ]
        )
    )
    assert event.response_mode == "resume"
    assert event.blocks_run is False
    assert suspender.suspended_batch_id is None
    assert (
        await agent.octomate.deferred_actions.get_batch(UUID(event.batch_id))
    ).status == "pending"
