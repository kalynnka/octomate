"""The react run-loop graph: StartTurn, ResumeTurn, RunAgent, ResolveDeferred,
and the `iter_react_graph_events` streaming bridge — no real LLM calls."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import cast

import anyio
import pytest
from pydantic import UUID7
from pydantic_ai import AgentRunResult, AgentRunResultEvent
from pydantic_ai.messages import (
    CompactionPart,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.tools import DeferredToolRequests, DeferredToolResults, ToolDenied
from pydantic_graph import End, Graph, GraphRunContext
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.database import async_session
from octomate.events import ActionBatchEvent
from octomate.managers import UserManager
from octomate.managers.files import FileManager
from octomate.nerve import Nerve
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.events import MessageEvent
from octomate.schemas.messages import ModelRequest as OctomateModelRequest
from octomate.schemas.segments import TextSegment
from octomate.schemas.thread import MessageBinding, ThreadCursor, ThreadMessage
from octomate.tentacles.agent import AgentDeps
from octomate.tentacles.stream import ReactStreamEvent
from tentacles.inkling.agent import Agent
from tentacles.inkling.capabilities.ask import AskCapability
from tentacles.inkling.deferred import DeferredResolver
from tentacles.inkling.prompts import SYSTEM_PROMPT
from tentacles.inkling.react import (
    ReactDeps,
    ReactGraphInput,
    ReactState,
    ResolveDeferred,
    ResumeTurn,
    RunAgent,
    StartTurn,
    build_react_graph,
    iter_react_graph_events,
)
from tests.support.agents import (
    ScriptedOutput,
    ScriptedTurn,
    build_non_stream_agent,
    build_scripted_agent,
)
from tests.support.managers import (
    FakeConversation,
    FakeConversationManager,
    a_conversation_manager,
    a_thread,
    a_thread_manager,
)


@dataclass
class StubResolver:
    results: DeferredToolResults
    calls: int = 0

    async def resolve(self, requests: DeferredToolRequests) -> DeferredToolResults:
        self.calls += 1
        return self.results


@dataclass
class StubSuspender:
    event: ActionBatchEvent | None = None
    suspended: list[DeferredToolRequests] = field(default_factory=list)

    async def suspend(self, requests: DeferredToolRequests) -> ActionBatchEvent | None:
        self.suspended.append(requests)
        return self.event

    async def pause(
        self, requests: DeferredToolRequests, *, batch_id: UUID7
    ) -> ActionBatchEvent:
        raise AssertionError("an Inkling run suspends; it never pauses live")

    async def request(self, requests: DeferredToolRequests) -> ActionBatchEvent:
        raise AssertionError("an Inkling run suspends; it never defers while running")


def _key() -> ChannelAddress:
    return ChannelAddress(
        channel_tentacle_id="test",
        chat_type="dm",
        chat_id="test",
        user_id="test",
    )


_THREAD = uuid7()


def _event(message_id: str, text: str, user_id: str = "test") -> MessageEvent:
    return MessageEvent(
        tentacle_id="test",
        message_id=message_id,
        chat_type="dm",
        chat_id="test",
        user_id=user_id,
        segments=[TextSegment(data={"text": text})],
        raw=text,
    )


def _deferred_requests() -> DeferredToolRequests:
    return DeferredToolRequests(
        calls=[
            ToolCallPart(
                tool_name="ask_questions",
                args={"questions": [{"question": "?"}]},
                tool_call_id="call_ask_1",
            )
        ]
    )


def _deps(
    *,
    agent: Agent[AgentDeps, ScriptedOutput] | None = None,
    conversations: FakeConversationManager | None = None,
    resolver: StubResolver | None = None,
    suspender: StubSuspender | None = None,
    run_name: str = "react",
) -> ReactDeps[ScriptedOutput, AgentDeps]:
    # The graph asks per deferral; a fixed stub is the same chain every time. No
    # stub leaves the hook itself absent, which is a different thing from a chain
    # that answers nothing.
    chain: list[DeferredResolver] = [] if resolver is None else [resolver]
    return ReactDeps(
        agent=agent or cast("Agent[AgentDeps, ScriptedOutput]", object()),
        conversation_manager=conversations or FakeConversationManager(),
        agent_deps=Octomate().managers,
        choose_resolvers=None if resolver is None else (lambda _conversation: chain),
        suspender=suspender,
        run_name=run_name,
    )


async def _ctx(
    deps: ReactDeps[ScriptedOutput, AgentDeps],
) -> GraphRunContext[ReactState, ReactDeps[ScriptedOutput, AgentDeps]]:
    return GraphRunContext(
        state=ReactState(
            conversation_address=_key(),
            conversation=await deps.conversation_manager.ensure(
                _THREAD, agent_tentacle_id="inkling", with_runs=False
            ),
        ),
        deps=deps,
    )


def _graph(
    start_node: ReactGraphInput[ScriptedOutput, AgentDeps],
) -> Graph[
    ReactState,
    ReactDeps[ScriptedOutput, AgentDeps],
    ReactGraphInput[ScriptedOutput, AgentDeps],
    AgentRunResult[ScriptedOutput],
]:
    return build_react_graph(start_node)


@pytest.mark.parametrize("answered", [0, 1, 2])
async def test_start_turn_denies_only_unanswered_calls_on_new_prompt(
    answered: int,
) -> None:
    calls = [
        ToolCallPart("ask_questions", {}, tool_call_id="first"),
        ToolCallPart("ask_questions", {}, tool_call_id="second"),
    ]
    history: list[ModelMessage] = [ModelResponse(parts=list(calls))]
    if answered:
        history.append(
            ModelRequest(
                parts=[
                    ToolReturnPart(
                        call.tool_name, "answered", tool_call_id=call.tool_call_id
                    )
                    for call in calls[:answered]
                ]
            )
        )
    conversation = FakeConversation(messages=list(history))
    recorder = FakeConversationManager(store={(_THREAD, "inkling", ""): conversation})
    node: StartTurn[ScriptedOutput, AgentDeps] = StartTurn(user_prompt="hi")

    nxt = await node.run(await _ctx(_deps(conversations=recorder)))

    assert isinstance(nxt, RunAgent)
    assert nxt.user_prompt == "hi"
    assert [tid for tid, _ in recorder.ensured] == [_THREAD]
    assert conversation.messages == history
    if answered == len(calls):
        assert nxt.deferred_results is None
    else:
        assert nxt.deferred_results is not None
        assert nxt.deferred_results.approvals == {
            call.tool_call_id: ToolDenied(
                "A new message arrived before a result was recorded. "
                "Check the current state before repeating an action with side effects."
            )
            for call in calls[answered:]
        }


async def test_start_turn_without_new_prompt_leaves_deferrals_alone() -> None:
    silent = FakeConversationManager()
    ctx = await _ctx(_deps(conversations=silent))
    silent.ensured.clear()
    nxt = await StartTurn[ScriptedOutput, AgentDeps](user_prompt=None).run(ctx)
    assert isinstance(nxt, RunAgent)
    assert silent.ensured == []
    assert nxt.deferred_results is None


async def test_resume_turn_requires_resolved_calls_or_approvals() -> None:
    node: ResumeTurn[ScriptedOutput, AgentDeps] = ResumeTurn(
        deferred_results=DeferredToolResults()
    )
    with pytest.raises(ValueError, match="at least one resolved call or approval"):
        await node.run(await _ctx(_deps()))

    results = DeferredToolResults()
    results.calls["call_ask_1"] = ["Ada"]
    nxt = await ResumeTurn[ScriptedOutput, AgentDeps](deferred_results=results).run(
        await _ctx(_deps())
    )
    assert isinstance(nxt, RunAgent)
    assert nxt.deferred_results is results


async def test_resolve_deferred_resolves_in_process_when_resolver_set() -> None:
    requests = _deferred_requests()
    results = DeferredToolResults()
    results.calls["call_ask_1"] = ["Ada"]
    resolver = StubResolver(results)

    node: ResolveDeferred[ScriptedOutput, AgentDeps] = ResolveDeferred(
        requests=requests, result=AgentRunResult(requests)
    )
    nxt = await node.run(await _ctx(_deps(resolver=resolver)))

    assert isinstance(nxt, RunAgent)
    # Merged into fresh results rather than passed through: a chain of one is still
    # a chain, and what reaches the runner is what the chain agreed on.
    assert nxt.deferred_results is not None
    assert nxt.deferred_results.calls == {"call_ask_1": ["Ada"]}
    assert resolver.calls == 1


async def test_resolve_deferred_asks_the_chooser_with_the_conversation_as_it_stands() -> (
    None
):
    """The posture that decides a deferral is read at the deferral, so one switched
    between rounds of a run lands on the next round rather than the next run."""
    conversations = FakeConversationManager()
    conversation = await conversations.ensure(_THREAD, agent_tentacle_id="inkling")
    conversation.permission_mode = "bypassPermissions"
    seen: list[str | None] = []

    def choose(each: Conversation) -> list[DeferredResolver]:
        seen.append(each.permission_mode)
        return []

    node: ResolveDeferred[ScriptedOutput, AgentDeps] = ResolveDeferred(
        requests=_deferred_requests(), result=AgentRunResult(_deferred_requests())
    )
    deps = _deps(conversations=conversations)
    deps.choose_resolvers = choose
    deps.suspender = StubSuspender()

    await node.run(await _ctx(deps))
    conversation.permission_mode = "dontAsk"
    await node.run(await _ctx(deps))

    assert seen == ["bypassPermissions", "dontAsk"]


async def test_resolve_deferred_suspends_when_the_chooser_declines_it() -> None:
    """A chooser answering None is the `default` posture: nothing in-process takes
    the deferral, so it goes to the human the same way an absent chooser's would."""
    suspender = StubSuspender()
    deps = _deps(suspender=suspender)
    deps.choose_resolvers = lambda _conversation: []
    requests = _deferred_requests()
    run_result: AgentRunResult[ScriptedOutput] = AgentRunResult(requests)

    node: ResolveDeferred[ScriptedOutput, AgentDeps] = ResolveDeferred(
        requests=requests, result=run_result
    )
    nxt = await node.run(await _ctx(deps))

    assert isinstance(nxt, End)
    assert nxt.data is run_result
    assert suspender.suspended == [requests]


async def test_resolve_deferred_returns_the_requests_when_nothing_can_answer() -> None:
    """A chooser that declines and no suspender: the requests go back to the caller,
    which is where a graph carrying neither hook would have left them."""
    deps = _deps()
    deps.choose_resolvers = lambda _conversation: []
    requests = _deferred_requests()
    run_result: AgentRunResult[ScriptedOutput] = AgentRunResult(requests)

    node: ResolveDeferred[ScriptedOutput, AgentDeps] = ResolveDeferred(
        requests=requests, result=run_result
    )
    nxt = await node.run(await _ctx(deps))

    assert isinstance(nxt, End)
    assert nxt.data is run_result


async def test_resolve_deferred_suspends_when_only_suspender_set() -> None:
    requests = _deferred_requests()
    suspender = StubSuspender()
    run_result: AgentRunResult[ScriptedOutput] = AgentRunResult(requests)

    node: ResolveDeferred[ScriptedOutput, AgentDeps] = ResolveDeferred(
        requests=requests, result=run_result
    )
    nxt = await node.run(await _ctx(_deps(suspender=suspender)))

    assert isinstance(nxt, End)
    assert nxt.data is run_result
    assert suspender.suspended == [requests]


async def test_resolve_deferred_requires_a_hook() -> None:
    requests = _deferred_requests()
    node: ResolveDeferred[ScriptedOutput, AgentDeps] = ResolveDeferred(
        requests=requests, result=AgentRunResult(requests)
    )
    with pytest.raises(RuntimeError, match="resolver or suspender"):
        await node.run(await _ctx(_deps()))


async def test_suspender_event_is_forwarded_on_stream() -> None:
    requests = _deferred_requests()
    batch_event = ActionBatchEvent(batch_id="b1")
    suspender = StubSuspender(event=batch_event)
    send, receive = anyio.create_memory_object_stream[ReactStreamEvent[ScriptedOutput]](
        10
    )
    deps = _deps(suspender=suspender)
    deps.event_send_stream = send

    node: ResolveDeferred[ScriptedOutput, AgentDeps] = ResolveDeferred(
        requests=requests, result=AgentRunResult(requests)
    )
    nxt = await node.run(await _ctx(deps))
    await send.aclose()

    assert isinstance(nxt, End)
    events = [event async for event in receive]
    await receive.aclose()
    assert events == [batch_event]


async def test_graph_ends_after_immediate_final_response() -> None:
    """If the model finalizes immediately, the loop ends after one RunAgent step."""
    agent = build_non_stream_agent()
    deps = _deps(agent=agent)

    start = StartTurn(user_prompt="just say done")
    result = await _graph(start).run(
        inputs=start,
        state=ReactState(
            conversation_address=_key(),
            conversation=await deps.conversation_manager.ensure(
                _THREAD, agent_tentacle_id="inkling", with_runs=False
            ),
        ),
        deps=deps,
    )

    assert result.output == "all done!"


async def test_run_agent_records_new_messages_with_run_name() -> None:
    agent = build_non_stream_agent()
    conversations = FakeConversationManager()
    deps = _deps(agent=agent, conversations=conversations, run_name="custom")

    start = StartTurn(user_prompt="just say done")
    await _graph(start).run(
        inputs=start,
        state=ReactState(
            conversation_address=_key(),
            conversation=await deps.conversation_manager.ensure(
                _THREAD, agent_tentacle_id="inkling", with_runs=False
            ),
        ),
        deps=deps,
    )

    assert len(conversations.runs) == 1
    _, run_label, messages = conversations.runs[0]
    assert run_label.startswith("custom:")
    assert messages
    # The recorded turn lands in the conversation the next ensure() serves.
    assert conversations.store[(_THREAD, "inkling", "")].messages == messages


@pytest.mark.parametrize("streaming", [False, True])
async def test_graph_continues_effective_context_without_reviving_history(
    in_memory_engine: AsyncEngine, streaming: bool
) -> None:
    manager = a_conversation_manager()
    conversation = await manager.ensure(await a_thread(), agent_tentacle_id="inkling")
    prior = await manager.record_agent_run(
        conversation,
        str(uuid7()),
        [
            ModelRequest(parts=[UserPromptPart("discarded prompt")]),
            ModelResponse(parts=[ToolCallPart("forgotten_tool", {}, "old-call")]),
        ],
    )
    assert prior is not None
    await manager.record_context_compaction(
        conversation,
        before=list(prior.messages),
        after=[
            OctomateModelRequest(parts=[CompactionPart(content="retained summary")])
        ],
        trigger="auto",
    )
    requests: list[list[ModelMessage]] = []

    def reply(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        requests.append(list(messages))
        return ModelResponse(parts=[TextPart("continued")])

    async def stream(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str]:
        requests.append(list(messages))
        yield "continued"

    agent = Agent(
        FunctionModel(function=reply, stream_function=stream), output_type=str
    )
    deps = ReactDeps(agent=agent, conversation_manager=manager, agent_deps=None)
    for prompt in ("continue", "continue again"):
        state = ReactState(
            conversation_address=_key(),
            conversation=await manager.get(
                conversation.id, with_runs=False, with_messages=True
            ),
        )
        start: StartTurn[str, None] = StartTurn(user_prompt=prompt)
        if streaming:
            async for _ in iter_react_graph_events(start, state=state, deps=deps):
                pass
        else:
            await build_react_graph(start).run(inputs=start, state=state, deps=deps)
    assert len(requests) == 2
    for messages in requests:
        assert any(
            isinstance(part, CompactionPart) and part.content == "retained summary"
            for message in messages
            for part in message.parts
        )
        assert "discarded prompt" not in str(messages)
        assert "old-call" not in str(messages)
    assert "continued" in str(requests[1])
    assert "discarded prompt" in str(await manager.history(conversation.id))


async def test_a_run_addressed_by_conversation_id_lands_there() -> None:
    # The graph resolves a pre-ensured conversation by id — the runner does not
    # know why it exists (a commissioned hand's child context), it just runs in
    # the context the spawner chose.
    agent = build_non_stream_agent()
    conversations = FakeConversationManager()
    parent = await conversations.ensure(_THREAD, agent_tentacle_id="inkling")
    child = await conversations.ensure(
        _THREAD,
        agent_tentacle_id="inkling",
        subagent_id="repo-audit",
        parent_conversation_id=parent.id,
    )
    deps = _deps(agent=agent, conversations=conversations, run_name="commission")

    start = StartTurn(user_prompt="do the delegated work")
    await _graph(start).run(
        inputs=start,
        state=ReactState(
            conversation_address=_key(),
            conversation=child,
        ),
        deps=deps,
    )

    assert child.messages  # the turn recorded into the child, not the parent
    assert not parent.messages
    assert child.runs  # and it hangs off the child conversation


async def test_run_agent_binds_request_sources_without_advancing_cursor(
    in_memory_engine: AsyncEngine,
) -> None:
    await a_thread(chat_id="test")
    address = _key()
    thread_manager = a_thread_manager(
        files=FileManager(), nerve=Nerve(), users=UserManager()
    )
    [first] = await thread_manager.record_inbounds([_event("m1", "first detail")])
    [second] = await thread_manager.record_inbounds(
        [_event("m2", "second detail", user_id="other")]
    )
    [trigger] = await thread_manager.record_inbounds([_event("m3", "wake now")])
    thread = await thread_manager.ensure(address)
    conversations = a_conversation_manager()
    agent = build_non_stream_agent()

    start = StartTurn(user_prompt="first detail\n\nsecond detail\n\nwake now")
    await _graph(start).run(
        inputs=start,
        state=ReactState(
            conversation_address=address,
            conversation=await conversations.ensure(
                thread.id, agent_tentacle_id="inkling", with_runs=False
            ),
            source_thread_message_ids=[first.id, second.id, trigger.id],
        ),
        deps=ReactDeps(
            agent=agent,
            conversation_manager=conversations,
            agent_deps=Octomate().managers,
            thread_manager=thread_manager,
        ),
    )

    conversation = await conversations.ensure(
        thread.id,
        agent_tentacle_id="inkling",
    )
    prompt_request = next(
        message
        for message in await conversations.history(conversation.id)
        if isinstance(message, OctomateModelRequest) and message.role == "user"
    )
    async with async_session() as session:
        bindings = await session.list(
            MessageBinding,
            limit=None,
            order_bys=[MessageBinding["position"]],
            expressions=[
                MessageBinding["model_message_id"] == prompt_request.id,
                MessageBinding["kind"] == "request_source",
            ],
        )
        stored_first = await session.one_or_none(
            ThreadMessage,
            expressions=[ThreadMessage["id"] == first.id],
        )
        assert stored_first is not None
        await stored_first.model_messages
        cursor = await session.get(ThreadCursor, thread.id)

    assert [binding.thread_message_id for binding in bindings] == [
        first.id,
        second.id,
        trigger.id,
    ]
    assert {binding.run_id for binding in bindings} == {
        next(iter(conversation.runs)).id
    }
    assert stored_first.model_messages[0].id == prompt_request.id
    assert cursor is None


async def test_deferred_resume_loop_skips_source_binding(
    in_memory_engine: AsyncEngine,
) -> None:
    # A deferred tool resolved in-process loops back to RunAgent with results and
    # no user prompt. The prompt-source binding belongs to the user-prompt turn;
    # the loop-back must skip it, not crash on the missing user ModelRequest.
    await a_thread(chat_id="test")
    address = _key()
    thread_manager = a_thread_manager(
        files=FileManager(), nerve=Nerve(), users=UserManager()
    )
    [trigger] = await thread_manager.record_inbounds([_event("m1", "please ask")])
    thread = await thread_manager.ensure(address)
    conversations = a_conversation_manager()
    agent, _ = build_scripted_agent(
        [
            ScriptedTurn(
                tool_name="ask_questions",
                args={"questions": [{"question": "?"}]},
                tool_call_id="call_ask_1",
            ),
            "all done!",
        ]
    )
    results = DeferredToolResults()
    results.calls["call_ask_1"] = ["Ada"]
    resolver = StubResolver(results)

    events = [
        event
        async for event in iter_react_graph_events(
            StartTurn(user_prompt="please ask"),
            state=ReactState(
                conversation_address=address,
                conversation=await conversations.ensure(
                    thread.id, agent_tentacle_id="inkling", with_runs=False
                ),
                source_thread_message_ids=[trigger.id],
            ),
            deps=ReactDeps(
                agent=agent,
                conversation_manager=conversations,
                agent_deps=Octomate().managers,
                thread_manager=thread_manager,
                choose_resolvers=lambda _conversation: [resolver],
            ),
        )
    ]

    result_events = [e for e in events if isinstance(e, AgentRunResultEvent)]
    assert result_events[-1].result.output == "all done!"

    conversation = await conversations.ensure(thread.id, agent_tentacle_id="inkling")
    prompt_request = next(
        message
        for message in await conversations.history(conversation.id)
        if isinstance(message, OctomateModelRequest) and message.role == "user"
    )
    async with async_session() as session:
        bindings = await session.list(
            MessageBinding,
            limit=None,
            expressions=[MessageBinding["kind"] == "request_source"],
        )
    # Bound exactly once, to the prompt turn's request; the loop-back added none.
    assert [binding.thread_message_id for binding in bindings] == [trigger.id]
    assert {binding.model_message_id for binding in bindings} == {prompt_request.id}


async def test_run_agent_streaming_sends_every_event_and_requires_result() -> None:
    agent, _ = build_scripted_agent(["all done!"])
    send, receive = anyio.create_memory_object_stream[ReactStreamEvent[ScriptedOutput]](
        100
    )
    deps = _deps(agent=agent)
    deps.event_send_stream = send

    node: RunAgent[ScriptedOutput, AgentDeps] = RunAgent(user_prompt="hi")
    nxt = await node.run(await _ctx(deps))
    await send.aclose()

    assert isinstance(nxt, End)
    events = [event async for event in receive]
    await receive.aclose()
    assert events, "the streaming path must forward the run's events"
    assert isinstance(events[-1], AgentRunResultEvent)
    assert events[-1].result.output == "all done!"

    # A stream that never yields the terminal result event is a broken contract.
    class SilentAgent:
        def stream_events(
            self, *args: object, **kwargs: object
        ) -> AsyncIterator[AgentRunResultEvent[ScriptedOutput]]:
            async def no_events() -> AsyncIterator[AgentRunResultEvent[ScriptedOutput]]:
                return
                yield  # makes this an async generator

            return no_events()

    silent_send, silent_receive = anyio.create_memory_object_stream[
        ReactStreamEvent[ScriptedOutput]
    ](100)
    silent_deps = _deps(agent=cast("Agent[AgentDeps, ScriptedOutput]", SilentAgent()))
    silent_deps.event_send_stream = silent_send

    with (
        silent_send,
        silent_receive,
        pytest.raises(RuntimeError, match="did not yield AgentRunResultEvent"),
    ):
        await RunAgent[ScriptedOutput, AgentDeps](user_prompt="hi").run(
            await _ctx(silent_deps)
        )


async def test_iter_react_graph_events_reraises_graph_error_after_drain() -> None:
    """A graph error is captured and re-raised in the consumer's own frame —
    the consumer is never cancelled mid-event by the failing background task."""

    async def boom(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str]:
        raise RuntimeError("model boom")
        yield ""  # pragma: no cover - marks this an async generator

    agent: Agent[AgentDeps, ScriptedOutput] = Agent(
        FunctionModel(stream_function=boom, model_name="scripted"),
        deps_type=AgentDeps,
        output_type=[str, DeferredToolRequests],
        capabilities=[AskCapability()],
        system_prompt=SYSTEM_PROMPT,
    )
    deps = _deps(agent=agent)
    received: list[ReactStreamEvent[ScriptedOutput]] = []

    # The block cannot shrink to one statement: what is asserted is that the error
    # escapes the streaming loop rather than the call that opened it.
    with pytest.raises(RuntimeError, match="model boom"):  # noqa: PT012
        async for event in iter_react_graph_events(
            StartTurn(user_prompt="hi"),
            state=ReactState(
                conversation_address=_key(),
                conversation=await deps.conversation_manager.ensure(
                    _THREAD, agent_tentacle_id="inkling", with_runs=False
                ),
            ),
            deps=deps,
        ):
            received.append(event)

    assert not any(isinstance(event, AgentRunResultEvent) for event in received)
