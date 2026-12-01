"""Canonical scripted agent-run event scenarios.

Each factory returns the event list a real agent run would stream — the
`StreamEvents` dialect `ChannelTentacle.consume` accepts (see
octomate/events.py). The same scripts back the mocked channel
tests, the `@trigger` live-replay tests, and `FakeAgent`'s reception output,
so the whole suite speaks one event dialect.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncGenerator, Sequence
from pathlib import Path

import anyio
from pydantic import TypeAdapter
from pydantic_ai import AgentRunResult, AgentRunResultEvent
from pydantic_ai.messages import (
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    PartDeltaEvent,
    PartEndEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
    ThinkingPart,
    ThinkingPartDelta,
    ToolCallPart,
    ToolCallPartDelta,
    ToolReturnPart,
)
from pydantic_ai.result import FinalResult
from pydantic_ai.tools import DeferredToolRequests

from octomate.events import (
    ActionBatchEvent,
    MessageSentEvent,
    ResultSegmentEvent,
    SubagentSettledEvent,
    SubagentStartedEvent,
    TodoCompletedEvent,
    TodoCreatedEvent,
    TodoDeletedEvent,
    TodoStatusChangedEvent,
    TodoUpdatedEvent,
)
from octomate.schemas.deferred import (
    ApprovalRequest,
    DeferredActionCollection,
    DeferredApproval,
    DeferredQuestion,
)
from octomate.schemas.segments import (
    CardData,
    CardSegment,
    ImageData,
    ImageSegment,
    MarkdownSegment,
    MessageSegment,
)
from octomate.schemas.todos import Todo
from octomate.tentacles.channel import ChannelOutput
from octomate.tentacles.stream import ReactStreamEvent
from octomate.types.json import JsonObject

ChannelScript = list[ReactStreamEvent[ChannelOutput]]

SCENARIO_CONVERSATION_ID = uuid.UUID("00000000-0000-7000-8000-000000000c70")
RECORDED_QUESTIONS = (
    Path(__file__).parent.parent / "src" / "events" / "inkling_questions.jsonl"
)


async def play(
    events: Sequence[ReactStreamEvent[ChannelOutput]],
    *,
    delay: float = 0.0,
) -> AsyncGenerator[ReactStreamEvent[ChannelOutput]]:
    """Play a script as the consume stream; `delay` paces the events so a live
    replay actually streams instead of arriving as one burst."""
    for event in events:
        if delay:
            await anyio.sleep(delay)
        yield event


def plain_answer(text: str = "hello from octomate") -> ChannelScript:
    """Only the terminal result — exercises the never-streamed-text fallback."""
    return [AgentRunResultEvent(AgentRunResult(text))]


def streamed_text(*deltas: str) -> ChannelScript:
    deltas = deltas or ("hello ", "from octomate")
    full = "".join(deltas)
    return [
        *text_part_events(*deltas),
        FinalResult[ChannelOutput](output=full),
        AgentRunResultEvent(AgentRunResult(full)),
    ]


def text_part_events(*deltas: str, index: int = 0) -> ChannelScript:
    if not deltas:
        return []
    return [
        PartStartEvent(index=index, part=TextPart(content=deltas[0])),
        *(
            PartDeltaEvent(index=index, delta=TextPartDelta(content_delta=delta))
            for delta in deltas[1:]
        ),
    ]


def narration(text: str, *, index: int = 1) -> ChannelScript:
    """One complete assistant text part — a mid-run progress note or the final
    reply — opened and closed so the channel posts it as its own message."""
    return [
        PartStartEvent(index=index, part=TextPart(content=text)),
        PartEndEvent(index=index, part=TextPart(content=text)),
    ]


def scenario_card_payload() -> JsonObject:
    return {
        "schema": "2.0",
        "header": {
            "title": {"tag": "plain_text", "content": "Scenario card"},
        },
        "body": {
            "elements": [{"tag": "markdown", "content": "card payload"}],
        },
    }


def slack_card_payload() -> JsonObject:
    return {
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "*Scenario card*\ncard payload",
                },
            }
        ],
    }


def reply_segments(
    *,
    image_file: str | None = "/tmp/octomate-scenario.png",
    card_payload: JsonObject | None = None,
) -> list[MessageSegment]:
    if card_payload is None:
        card_payload = scenario_card_payload()
    segments: list[MessageSegment] = [
        MarkdownSegment(
            data={"text": "## Scenario\nA *markdown* reply segment."},
        ),
        CardSegment(data=CardData(payload=card_payload)),
    ]
    if image_file is not None:
        segments.insert(
            1,
            ImageSegment(
                data=ImageData(
                    file=image_file,
                    name="scenario.png",
                    summary="a scenario image",
                ),
            ),
        )
    return segments


def segments_reply(
    *,
    image_file: str | None = "/tmp/octomate-scenario.png",
    card_payload: JsonObject | None = None,
) -> ChannelScript:
    segments = reply_segments(image_file=image_file, card_payload=card_payload)
    return [
        *segment_result_events(segments),
        FinalResult[ChannelOutput](output=segments),
        AgentRunResultEvent(AgentRunResult(segments)),
    ]


def segment_result_events(
    segments: list[MessageSegment], *, index: int = 0
) -> ChannelScript:
    payload = json.dumps(
        {"response": [segment.model_dump(mode="json") for segment in segments]},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    split_at = max(1, len(payload) // 2)
    return [
        PartStartEvent(
            index=index,
            part=ToolCallPart(
                tool_name="final_result",
                args=payload[:split_at],
                tool_call_id=f"call_final_result_{index}",
            ),
        ),
        PartDeltaEvent(
            index=index,
            delta=ToolCallPartDelta(args_delta=payload[split_at:]),
        ),
        *(ResultSegmentEvent(segment=segment) for segment in segments),
    ]


def plain_segments(
    *,
    image_file: str | None = "/tmp/octomate-scenario.png",
    card_payload: JsonObject | None = None,
) -> ChannelScript:
    """Only the terminal result, carrying a list of message segments."""
    return [
        AgentRunResultEvent(
            AgentRunResult(
                reply_segments(image_file=image_file, card_payload=card_payload)
            )
        )
    ]


def thinking_and_tools(answer: str = "the lookup finished cleanly") -> ChannelScript:
    return [
        PartStartEvent(index=0, part=ThinkingPart(content="Let me check")),
        PartDeltaEvent(index=0, delta=ThinkingPartDelta(content_delta=" the docs.")),
        PartEndEvent(index=0, part=ThinkingPart(content="Let me check the docs.")),
        FunctionToolCallEvent(
            part=ToolCallPart(
                tool_name="lookup",
                args={"query": "octomate"},
                tool_call_id="call_lookup_1",
            )
        ),
        FunctionToolResultEvent(
            ToolReturnPart(
                tool_name="lookup",
                content={"ok": True},
                tool_call_id="call_lookup_1",
            )
        ),
        *streamed_text(answer),
    ]


def scenario_todos() -> tuple[Todo, Todo]:
    """The (completed, in-progress) pair the todo scenarios mutate."""
    plan = Todo(
        conversation_id=SCENARIO_CONVERSATION_ID,
        ref="T1",
        content="Outline the plan",
        status="completed",
    )
    docs = Todo(
        conversation_id=SCENARIO_CONVERSATION_ID,
        ref="T2",
        content="Find the docs",
        active_form="Finding the docs",
        status="in_progress",
        position=1,
    )
    return plan, docs


def todo_progress(answer: str = "tasks updated") -> ChannelScript:
    plan, docs = scenario_todos()
    return [
        TodoCreatedEvent(todo=plan.model_copy(update={"status": "pending"})),
        TodoCreatedEvent(todo=docs.model_copy(update={"status": "pending"})),
        TodoStatusChangedEvent(
            todo=docs,
            previous=docs.model_copy(update={"status": "pending"}),
        ),
        TodoCompletedEvent(todo=plan),
        *streamed_text(answer),
    ]


def batch_actions() -> tuple[DeferredQuestion, DeferredApproval]:
    question = DeferredQuestion(
        tool_name="ask_questions",
        tool_call_id="call_ask_1",
        args={"question": "Which option should I take?", "choices": ["A", "B"]},
    )
    approval = DeferredApproval(
        tool_name="deploy",
        tool_call_id="call_deploy_1",
        args=ApprovalRequest(tool_name="deploy"),
    )
    return question, approval


def batch_requests() -> DeferredToolRequests:
    return DeferredToolRequests(
        calls=[
            ToolCallPart(
                tool_name="ask_questions",
                args={"questions": [{"question": "Which option should I take?"}]},
                tool_call_id="call_ask_1",
            )
        ],
        approvals=[
            ToolCallPart(tool_name="deploy", args={}, tool_call_id="call_deploy_1")
        ],
    )


def recorded_questions(batch_id: uuid.UUID) -> list[DeferredQuestion]:
    """The questions a real Inkling run asked, recorded by
    `scripts/capture_inkling_events.py --questions`: a multi-select question,
    then a single pick."""
    *_, last = RECORDED_QUESTIONS.read_text().splitlines()
    result = TypeAdapter(AgentRunResultEvent[DeferredToolRequests]).validate_json(last)
    return [
        action.model_copy(update={"batch_id": batch_id})
        for action in DeferredActionCollection.validate_python(result.result.output)
        if isinstance(action, DeferredQuestion)
    ]


def action_batch(
    *,
    batch_id: str = "batch-1",
    questions: list[DeferredQuestion] | None = None,
    approvals: list[DeferredApproval] | None = None,
) -> ChannelScript:
    """A suspended run: the batch event, then the deferred terminal result."""
    if questions is None or approvals is None:
        question, approval = batch_actions()
        questions = [question] if questions is None else questions
        approvals = [approval] if approvals is None else approvals
    return [
        ActionBatchEvent(batch_id=batch_id, questions=questions, approvals=approvals),
        AgentRunResultEvent(AgentRunResult(batch_requests())),
    ]


def plan_tool_noise(answer: str = "no plan rendered") -> ChannelScript:
    """A tool call/result pair `should_skip_plan_tool` must drop."""
    return [
        FunctionToolCallEvent(
            part=ToolCallPart(
                tool_name="ask_questions",
                args={"questions": []},
                tool_call_id="call_plan_1",
            )
        ),
        FunctionToolResultEvent(
            ToolReturnPart(
                tool_name="ask_questions",
                content="deferred",
                tool_call_id="call_plan_1",
            )
        ),
        *streamed_text(answer),
    ]


def message_sent(
    segments: list[MessageSegment] | None = None,
    *,
    answer: str = "all set",
) -> ChannelScript:
    """A `send` tool call/result pair (which the timeline skips) plus the
    `MessageSentEvent` the capability injects, then the closing streamed reply."""
    if segments is None:
        segments = [MarkdownSegment(data={"text": "progress update"})]
    event = MessageSentEvent(segments=segments)
    return [
        FunctionToolCallEvent(
            part=ToolCallPart(
                tool_name="send",
                args={"segments": [seg.model_dump() for seg in segments]},
                tool_call_id="call_send_1",
            )
        ),
        FunctionToolResultEvent(
            ToolReturnPart(
                tool_name="send",
                content="sent",
                tool_call_id="call_send_1",
                metadata=[event],
            )
        ),
        event,
        *streamed_text(answer),
    ]


def agent_run() -> ChannelScript:
    """A real read-only GitHub + Linear lookup as the react graph streamed it
    (captured with ``scripts/capture_inkling_events.py --mcp``, then condensed
    and de-identified): the agent thinks, discovers the MCP tools via ToolSearch,
    then drops a one-line note before each tool call and closes with a summary.

    The timeline scenario — folding plan tasks (thinking + several github_/
    linear_ tool calls) interleaved with the agent's narration messages, which
    each post as their own message. Exercises the alternating plan/message
    rendering the streaming feelers drive."""
    answer = (
        "All read-only — here's what I found 🐙\n\n"
        '*GitHub `pydantic/pydantic-ai`* — "AI Agent Framework, the Pydantic '
        'way", 17,812⭐, 635 open issues. Recent: #5966 Native minimax support, '
        "#5964 AGUIAdapter reorders ToolReturnPart.\n\n"
        "*Linear* — teams China, Vita, DevOps. Recent in Vita: VITA-909 "
        "progressive-loading taxonomy (Triaged), VITA-908 New Chat loading state "
        "(In Progress).\n\nNothing was created or modified — pure reads. 🌊"
    )
    return [
        PartStartEvent(index=0, part=ThinkingPart(content="I need to look up the")),
        PartDeltaEvent(
            index=0,
            delta=ThinkingPartDelta(
                content_delta=" GitHub and Linear tools before I can read anything."
            ),
        ),
        PartEndEvent(
            index=0,
            part=ThinkingPart(
                content="I need to look up the GitHub and Linear tools "
                "before I can read anything."
            ),
        ),
        *narration("I'll start by finding the right GitHub and Linear tools."),
        FunctionToolCallEvent(
            part=ToolCallPart(
                tool_name="search_tools",
                args={
                    "queries": [
                        "github repository search",
                        "github issues list",
                        "linear teams issues",
                    ]
                },
                tool_call_id="call_search_1",
            )
        ),
        FunctionToolResultEvent(
            ToolReturnPart(
                tool_name="search_tools",
                content={
                    "discovered": [
                        "github_search_repositories",
                        "github_list_issues",
                        "linear_list_teams",
                        "linear_list_issues",
                    ]
                },
                tool_call_id="call_search_1",
            )
        ),
        *narration("Step 1: Searching GitHub for the pydantic/pydantic-ai repo."),
        FunctionToolCallEvent(
            part=ToolCallPart(
                tool_name="github_search_repositories",
                args={"query": "repo:pydantic/pydantic-ai", "minimal_output": False},
                tool_call_id="call_gh_repos_1",
            )
        ),
        FunctionToolResultEvent(
            ToolReturnPart(
                tool_name="github_search_repositories",
                content={
                    "full_name": "pydantic/pydantic-ai",
                    "description": "AI Agent Framework, the Pydantic way",
                    "stars": 17812,
                    "open_issues": 635,
                    "language": "Python",
                },
                tool_call_id="call_gh_repos_1",
            )
        ),
        *narration("Step 2: Listing a few open issues on pydantic/pydantic-ai."),
        FunctionToolCallEvent(
            part=ToolCallPart(
                tool_name="github_list_issues",
                args={
                    "owner": "pydantic",
                    "repo": "pydantic-ai",
                    "state": "OPEN",
                    "perPage": 5,
                },
                tool_call_id="call_gh_issues_1",
            )
        ),
        FunctionToolResultEvent(
            ToolReturnPart(
                tool_name="github_list_issues",
                content={
                    "issues": [
                        {
                            "number": 5966,
                            "title": "Native minimax support",
                            "labels": ["feature", "new models"],
                        },
                        {
                            "number": 5964,
                            "title": "AGUIAdapter.dump_messages reorders "
                            "ToolReturnPart after UserPromptPart",
                            "labels": ["bug", "AG-UI"],
                        },
                    ]
                },
                tool_call_id="call_gh_issues_1",
            )
        ),
        *narration("Step 3a: Listing your Linear teams."),
        FunctionToolCallEvent(
            part=ToolCallPart(
                tool_name="linear_list_teams",
                args={"limit": 10},
                tool_call_id="call_lin_teams_1",
            )
        ),
        FunctionToolResultEvent(
            ToolReturnPart(
                tool_name="linear_list_teams",
                content={"teams": ["China", "Vita", "DevOps"]},
                tool_call_id="call_lin_teams_1",
            )
        ),
        *narration('Step 3b: Pulling a few recent issues from the "Vita" team.'),
        FunctionToolCallEvent(
            part=ToolCallPart(
                tool_name="linear_list_issues",
                args={"limit": 5, "orderBy": "updatedAt", "team": "Vita"},
                tool_call_id="call_lin_issues_1",
            )
        ),
        FunctionToolResultEvent(
            ToolReturnPart(
                tool_name="linear_list_issues",
                content={
                    "issues": [
                        {
                            "id": "VITA-909",
                            "title": "HTML generation: progressive-loading taxonomy",
                            "state": "Triaged",
                        },
                        {
                            "id": "VITA-908",
                            "title": "Fix New Chat loading state during background run",
                            "state": "In Progress",
                        },
                    ]
                },
                tool_call_id="call_lin_issues_1",
            )
        ),
        *narration(answer),
        FinalResult[ChannelOutput](output=answer),
        AgentRunResultEvent(AgentRunResult(answer)),
    ]


def mid_run_notice(
    notice: str = "The docs don't cover this — I'm trying another way.",
    answer: str = "Found it: pinning the dependency fixes the flake.",
) -> ChannelScript:
    """A run that pauses to tell the user it is changing course: one round of
    timeline work, a streamed notice, then a second round — with the first
    round's slow tool finishing only after the new round began — and the final
    answer. Exercises the consumers' timeline rotation."""
    return [
        PartStartEvent(index=0, part=ThinkingPart(content="Checking the docs first.")),
        PartEndEvent(index=0, part=ThinkingPart(content="Checking the docs first.")),
        FunctionToolCallEvent(
            part=ToolCallPart(
                tool_name="lookup",
                args={"query": "flaky build"},
                tool_call_id="call_slow_1",
            )
        ),
        # The notice streams while lookup is still running.
        *text_part_events(
            notice[: len(notice) // 2],
            notice[len(notice) // 2 :],
            index=1,
        ),
        # A new round begins: consumers rotate to a fresh timeline; the
        # in-flight lookup still finishes into the previous one.
        PartStartEvent(
            index=1, part=ThinkingPart(content="Reading the build logs instead.")
        ),
        PartEndEvent(
            index=1, part=ThinkingPart(content="Reading the build logs instead.")
        ),
        FunctionToolResultEvent(
            ToolReturnPart(
                tool_name="lookup",
                content={"matches": 0},
                tool_call_id="call_slow_1",
            )
        ),
        FunctionToolCallEvent(
            part=ToolCallPart(
                tool_name="read_logs",
                args={"job": "build", "tail": 50},
                tool_call_id="call_logs_1",
            )
        ),
        FunctionToolResultEvent(
            ToolReturnPart(
                tool_name="read_logs",
                content={"hint": "unpinned dependency"},
                tool_call_id="call_logs_1",
            )
        ),
        *streamed_text(answer),
    ]


def subagent_run() -> ChannelScript:
    """Two parallel commissions from a real DeepSeek Flash Inkling capture, condensed
    to stable tool events and de-identified for live channel replay, with the
    accomplice lifecycle the gateway capability puts around them."""
    timeline_report = (
        "1. **Append-Only** — Once an event is added, it cannot be modified, "
        "deleted, or reordered.\n"
        "2. **Monotonic Order** — Each new event follows every preceding event.\n"
        "3. **Unique Identity** — Every event has an identifier that never repeats."
    )
    failure_report = (
        "1. **Agent crash mid-response** — Preserve completed reasoning and "
        "intermediate data for diagnosis.\n"
        "2. **Unrecoverable tool timeout** — Keep collected results so retries do "
        "not repeat completed work.\n"
        "3. **Parent supervisor termination** — Retain accomplished work so the "
        "parent can resume, roll back, or accept it."
    )
    answer = (
        "Both subagents completed independently. The timeline contract is "
        "append-only, ordered, and uniquely identified; failure review keeps "
        "partial work available after crashes, timeouts, and cancellation."
    )
    return [
        PartStartEvent(
            index=0,
            part=ThinkingPart(content="I need to discover the available route"),
        ),
        PartEndEvent(
            index=0,
            part=ThinkingPart(
                content="I need to discover the available route, then commission "
                "both independent reviews."
            ),
        ),
        FunctionToolCallEvent(
            ToolCallPart(
                tool_name="inspect",
                args={"reveal": "routes"},
                tool_call_id="call_inspect_subagents",
            )
        ),
        FunctionToolResultEvent(
            ToolReturnPart(
                tool_name="inspect",
                content=[
                    {
                        "agent_id": "capture-accomplice",
                        "model": "deepseek:deepseek-v4-flash",
                        "meta": {
                            "description": "independent analysis for capture tests"
                        },
                    }
                ],
                tool_call_id="call_inspect_subagents",
            )
        ),
        *narration("I found the route and am starting both reviews in parallel."),
        SubagentStartedEvent(
            invocation_id="call_commission_timeline",
            kind="commission",
            name="timeline-contract",
        ),
        FunctionToolCallEvent(
            ToolCallPart(
                tool_name="commission",
                args={
                    "name": "timeline-contract",
                    "agent_id": "capture-accomplice",
                    "model": "deepseek:deepseek-v4-flash",
                    "brief": "List three invariants for an independent timeline.",
                },
                tool_call_id="call_commission_timeline",
            )
        ),
        SubagentStartedEvent(
            invocation_id="call_commission_failures",
            kind="commission",
            name="failure-review",
        ),
        FunctionToolCallEvent(
            ToolCallPart(
                tool_name="commission",
                args={
                    "name": "failure-review",
                    "agent_id": "capture-accomplice",
                    "model": "deepseek:deepseek-v4-flash",
                    "brief": "List three failures where partial work must survive.",
                },
                tool_call_id="call_commission_failures",
            )
        ),
        SubagentSettledEvent(
            invocation_id="call_commission_timeline",
            status="completed",
            response=timeline_report,
        ),
        FunctionToolResultEvent(
            ToolReturnPart(
                tool_name="commission",
                content=timeline_report,
                tool_call_id="call_commission_timeline",
            )
        ),
        SubagentSettledEvent(
            invocation_id="call_commission_failures",
            status="completed",
            response=failure_report,
        ),
        FunctionToolResultEvent(
            ToolReturnPart(
                tool_name="commission",
                content=failure_report,
                tool_call_id="call_commission_failures",
            )
        ),
        *streamed_text(answer),
    ]


def showcase(
    *,
    image_file: str | None = None,
    card_payload: JsonObject | None = None,
) -> ChannelScript:
    """Thinking, tools, display events, and segments for visual inspection."""
    plan, docs = scenario_todos()
    pending_plan = plan.model_copy(update={"status": "pending"})
    pending_docs = docs.model_copy(update={"status": "pending"})
    updated_docs = pending_docs.model_copy(update={"content": "Find current docs"})
    segments = reply_segments(image_file=image_file, card_payload=card_payload)
    return [
        PartStartEvent(index=0, part=ThinkingPart(content="Planning the showcase")),
        PartDeltaEvent(index=0, delta=ThinkingPartDelta(content_delta=" run.")),
        PartEndEvent(index=0, part=ThinkingPart(content="Planning the showcase run.")),
        FunctionToolCallEvent(
            part=ToolCallPart(
                tool_name="lookup",
                args={"query": "octomate"},
                tool_call_id="call_lookup_1",
            )
        ),
        FunctionToolResultEvent(
            ToolReturnPart(
                tool_name="lookup",
                content={"ok": True},
                tool_call_id="call_lookup_1",
            )
        ),
        TodoCreatedEvent(todo=pending_plan),
        TodoCreatedEvent(todo=pending_docs),
        TodoUpdatedEvent(todo=updated_docs, previous=pending_docs),
        TodoStatusChangedEvent(
            todo=docs,
            previous=updated_docs,
        ),
        TodoCompletedEvent(todo=plan),
        TodoDeletedEvent(todo=docs),
        MessageSentEvent(
            segments=[MarkdownSegment(data={"text": "Showcase events rendered."})]
        ),
        *segment_result_events(segments, index=1),
        FinalResult[ChannelOutput](output=segments),
        AgentRunResultEvent(AgentRunResult(segments)),
    ]
