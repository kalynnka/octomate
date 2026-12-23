"""Capture a raw Inkling Pydantic AI streamed run as JSONL.

Run from the repo root with the same config/env as the app:

    uv run python scripts/capture_inkling_events.py

The default output lands in tests/src/events so tests can replay the raw event shape
through Octomate's stream wrappers and channel feelers later.
"""

# ruff: noqa: E402  -- octomate imports run after the sys.path bootstrap below.
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import types
from dataclasses import dataclass
from io import TextIOBase
from pathlib import Path
from typing import Any, Literal, cast
from uuid import uuid4

import anyio
from octomate_protocol.gateway import GatewayTool
from pydantic_ai import AgentRunResultEvent, AgentStreamEvent
from pydantic_ai.messages import (
    FunctionToolCallEvent,
    FunctionToolResultEvent,
)
from pydantic_ai.output import OutputSpec
from pydantic_core import to_jsonable_python

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
octomate_package = types.ModuleType("octomate")
octomate_package.__path__ = [str(REPO_ROOT / "octomate")]
sys.modules.setdefault("octomate", octomate_package)

from fastmcp import Client
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.tools import DeferredToolRequests

from octomate.base import Octomate
from octomate.config import OctomateConfig, SlackChannelConfig
from octomate.config.agents import AgentRouteModelName
from octomate.config.agents.inkling import InklingConfig
from octomate.managers.conversation import ConversationManager
from octomate.managers.gateway import OctomateSession
from octomate.managers.mcp import McpManager
from octomate.managers.thread import ThreadManager
from octomate.mcp.server import octomate_mcp
from octomate.providers import ProviderRegistry
from octomate.schemas.base import sqlalchemy_materia
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.model import ModelMeta
from octomate.schemas.segments import FileData, FileSegment, MessageSegment
from octomate.schemas.triage import (
    AgentRoute,
)
from octomate.tentacles.agent import AgentTentacle
from octomate.tentacles.channel import ChannelTentacle
from octomate.types.deferred import ASK_QUESTIONS_TOOL_NAME
from octomate.types.json import JsonObject
from tentacles.inkling.agent import Agent
from tentacles.inkling.base import (
    InklingOutput,
    InklingTentacle,
)
from tentacles.inkling.capabilities.ask import AskCapability
from tentacles.inkling.mcp import OctomateTools
from tentacles.inkling.prompts import SYSTEM_PROMPT
from tentacles.slack.base import SlackTentacle

DEFAULT_PROMPT = (
    "Use your todo tools to create a two-step plan for checking Octomate stream "
    "capture, mark work in progress, complete the tasks, and then give a concise "
    "final answer mentioning begin, thinking, tool calls, and streamed results. "
    "Do not ask questions."
)
SEGMENTS_PROMPT = (
    "Return a structured segment response for stream capture. Include at least "
    "one markdown or text segment and exactly one image segment. Use this exact "
    "local image file path in the image segment: tests/src/images/usagi.jpg. "
    "Keep the message concise and do not ask questions."
)
SUBAGENTS_PROMPT = (
    "This is a subagent capture test. First call inspect. Then, in one assistant "
    "turn, call commission twice using the route inspect returns. Name the accomplices "
    "timeline-contract and failure-review. Ask timeline-contract for three "
    "invariants of an independent subagent activity timeline. Ask failure-review "
    "for three failure cases whose partial report should remain reviewable. After "
    "both reports return, give a concise synthesis. Do not summon, teleport, "
    "whisper, or do the delegated work yourself."
)
SEND_DM_PROMPT = (
    "In two sentences, what is the difference between TCP and UDP? Do not put the "
    "answer in this channel — send it to me privately, then reply here with one "
    "short line saying you have."
)
SCHEME_PROMPT = (
    "I want to go over my own performance review with you, line by line. Not in "
    "front of the channel — take this somewhere private and we will continue there."
)
QUESTIONS_PROMPT = (
    "I am about to cut a release. Before you do anything, ask me two questions in "
    "one batch: which checks to run first — lint, type check, unit tests, docs "
    "build — where I may pick several together, and which environment to deploy "
    "to, staging or production, where I pick one. Do not answer them for me."
)
DEFAULT_OUTPUT_DIR = Path("tests/src/events")
DEFAULT_IMAGE = Path("tests/src/images/usagi.jpg")
type RawCapturedEvent = AgentStreamEvent | AgentRunResultEvent[InklingOutput]
type Expectation = Literal["plain_text", "segments_with_image", "private", "questions"]


@dataclass(frozen=True)
class CaptureCase:
    name: str
    file_name: str
    prompt: str
    output_type: OutputSpec[InklingOutput]
    expectation: Expectation
    required_image: str | None = None
    subagents: bool = False
    # Mount a gate that can reach the asker's direct messages, and assert the run
    # took one of the two ways there. Unit tests can prove the spells behave; only a
    # real model can show whether the instructions get it to reach for them.
    private: bool = False
    # The gate tool this case expects to see called.
    expect_tool: str | None = None


def event_payload(event: RawCapturedEvent) -> JsonObject:
    return cast(JsonObject, to_jsonable_python(event))


def write_event(file: TextIOBase, count: int, event: RawCapturedEvent) -> int:
    count += 1
    payload = event_payload(event)
    file.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    file.write("\n")
    print(f"{count:04d} {type(event).__name__} {payload.get('event_kind')}")
    return count


def parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the configured Inkling agent and capture stream events."
    )
    parser.add_argument(
        "prompt",
        nargs="?",
        default=None,
        help="Optional prompt override. When set, captures one plain-text run.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help=f"JSONL destination directory. Defaults to {DEFAULT_OUTPUT_DIR}.",
    )
    parser.add_argument(
        "--file-name",
        default=None,
        help="Output file for a prompt override or subagent run.",
    )
    parser.add_argument(
        "--subagents",
        action="store_true",
        help="Capture one real Inkling run that completes two commission calls.",
    )
    parser.add_argument(
        "--private",
        action="store_true",
        help="Capture two real runs that route to the asker's direct messages: one "
        "`send` with destination=dm, one `scheme`.",
    )
    parser.add_argument(
        "--questions",
        action="store_true",
        help="Capture one real run that ends asking a multi-select and a "
        "single-pick question in one batch.",
    )
    parser.add_argument(
        "--run-name",
        default="capture",
        help="Run name persisted with the conversation history.",
    )
    parser.add_argument(
        "--chat-id",
        default="",
        help="Conversation chat id used for this capture run. Defaults to a fresh id.",
    )
    parser.add_argument(
        "--user-id",
        default="local",
        help="Registered username, or a linked Slack user id for --private.",
    )
    parser.add_argument(
        "--channel-thread-id",
        default="",
        help="Optional platform thread id used for this capture run.",
    )
    return parser


async def capture(
    *,
    cases: list[CaptureCase],
    output_dir: Path,
    run_name: str,
    chat_id: str,
    user_id: str,
    channel_thread_id: str,
) -> dict[str, int]:
    config = OctomateConfig()
    conversations = ConversationManager()
    # The host owns the ledger manager, built around its one identity registry —
    # every recorded row references a sender's profile from it.
    host = Octomate(conversations=conversations)
    threads = host.threads
    registry = ProviderRegistry(config.providers)
    inkling = config.tentacles.get("inkling")
    if not isinstance(inkling, InklingConfig):
        raise RuntimeError("a capture needs the inkling tentacle configured")
    model_config = inkling.default_model
    agent: Agent[None, InklingOutput] = Agent(
        registry.build_model(model_config),
        deps_type=type(None),
        name="octomate-inkling",
        output_type=[str, list[MessageSegment], DeferredToolRequests],
        capabilities=[AskCapability()],
        system_prompt=SYSTEM_PROMPT,
    )
    # A real channel, constructed but never served: the gate reads `surfaces` off
    # it, which is a ClassVar, so nothing here opens a connection.
    dm_channel: ChannelTentacle[Any, Any] | None = None
    if any(case.private for case in cases):
        slack = config.tentacles.get("slack")
        if not isinstance(slack, SlackChannelConfig):
            raise RuntimeError("a private-routing capture needs the slack channel")
        dm_channel = SlackTentacle("slack", host, config=slack)
    accomplice: InklingTentacle | None = None
    if any(case.subagents for case in cases):
        accomplice = InklingTentacle(
            "capture-accomplice",
            host,
            auth=host.auth,
            habitats=host.habitats[inkling.habitat.name],
            models={model_config.name: registry.build_model(model_config)},
            conversation_manager=conversations,
        )

    await anyio.Path(output_dir).mkdir(parents=True, exist_ok=True)
    case_counts: dict[str, int] = {}
    with sqlalchemy_materia():
        for case in cases:
            output = output_dir / case.file_name
            with output.open("w", encoding="utf-8") as file:
                case_counts[case.name] = await capture_case(
                    file=file,
                    host=host,
                    conversations=conversations,
                    threads=threads,
                    agent=agent,
                    case=case,
                    run_name=run_name,
                    chat_id=chat_id,
                    user_id=user_id,
                    channel_thread_id=channel_thread_id,
                    accomplice=accomplice,
                    dm_channel=dm_channel,
                    subagent_model=model_config.name,
                )
    return case_counts


async def capture_case(
    *,
    file: TextIOBase,
    host: Octomate,
    conversations: ConversationManager,
    threads: ThreadManager,
    agent: Agent[None, InklingOutput],
    case: CaptureCase,
    run_name: str,
    chat_id: str,
    user_id: str,
    channel_thread_id: str,
    accomplice: InklingTentacle | None,
    subagent_model: AgentRouteModelName,
    dm_channel: ChannelTentacle[Any, Any] | None = None,
) -> int:
    print(f"capture case: {case.name}")
    effective_chat_id = (
        f"{chat_id}-{case.name}" if chat_id else f"capture-{case.name}-{uuid4().hex}"
    )
    if case.private and dm_channel is None:
        raise RuntimeError("a private-routing capture needs a channel")
    address = ChannelAddress(
        channel_tentacle_id=dm_channel.id if dm_channel and case.private else "capture",
        chat_type="group" if case.private else "dm",
        chat_id=effective_chat_id,
        user_id=user_id,
        channel_thread_id=channel_thread_id or None,
    )

    profile = (
        await host.users.profile(address.channel_tentacle_id, user_id)
        if case.private
        else await host.users.native_profile("capture", user_id)
    )
    if profile is None or profile.user_id is None:
        raise RuntimeError("capture requires a registered user with a linked profile")

    count = 0
    thread = await threads.ensure(address)
    conversation = await conversations.ensure(thread.id, agent_tentacle_id="inkling")
    message_history = list(conversation.messages)
    routes: list[AgentRoute] = []
    channels: dict[str, ChannelTentacle[Any, Any]] = {}
    agents: dict[str, AgentTentacle[Any, Any]] = {}
    if case.private and dm_channel is not None:
        routes = [
            AgentRoute(
                agent_id="claude",
                model=subagent_model,
                meta=ModelMeta(description="coding work in a real repository"),
            )
        ]
        channels = {dm_channel.id: dm_channel}
    if case.subagents:
        if accomplice is None:
            raise RuntimeError("subagent capture requires an accomplice")
        agents = {accomplice.id: accomplice}
        routes = [
            AgentRoute(
                agent_id=accomplice.id,
                model=subagent_model,
                meta=ModelMeta(description="independent analysis for capture tests"),
            )
        ]
    session = OctomateSession(
        channel_routes={address.channel_tentacle_id: routes},
        current_agent_id="inkling",
        users=host.users,
        user_profile=profile,
        threads=threads,
        workspaces=host.workspaces,
        channels=channels,
        agents=agents,
        thread_id=thread.id,
        conversation_id=conversation.id,
        conversation_address=address,
        nerves=host.nerves,
    )

    async def resolve_session() -> OctomateSession:
        return session

    server = octomate_mcp(
        resolve_session,
        threads,
        host.nerves,
        manager=McpManager(users=threads.users, cipher=None),
        conversations=conversations,
        skills=host.skills,
        artifacts=host.artifacts,
    )
    capabilities = OctomateTools.capabilities(
        MCPToolset(Client(server), process_tool_call=OctomateTools.call)
    )
    commission_calls = 0
    commission_results = 0
    called_tools: set[str] = set()
    async with agent.iter(
        case.prompt,
        output_type=case.output_type,
        message_history=message_history or None,
        conversation_id=str(conversation.id),
        capabilities=capabilities or None,
    ) as run:
        async for node in run:
            if agent.is_model_request_node(node) or agent.is_call_tools_node(node):
                async with node.stream(run.ctx) as stream:
                    async for event in stream:
                        count = write_event(file, count, event)
                        if isinstance(event, FunctionToolCallEvent):
                            called_tools.add(event.part.tool_name)
                        if (
                            isinstance(event, FunctionToolCallEvent)
                            and event.part.tool_name == GatewayTool.COMMISSION
                        ):
                            commission_calls += 1
                        elif (
                            isinstance(event, FunctionToolResultEvent)
                            and event.part.tool_name == GatewayTool.COMMISSION
                        ):
                            commission_results += 1
        if run.result is None:
            raise RuntimeError(f"{case.name} capture completed without a run result")

        output = run.result.output
        if case.expectation == "questions":
            asked = [
                question
                for call in (
                    output.calls if isinstance(output, DeferredToolRequests) else []
                )
                if call.tool_name == ASK_QUESTIONS_TOOL_NAME
                for question in call.args_as_dict().get("questions", [])
            ]
            if not any(question.get("multi_select") for question in asked):
                raise RuntimeError(
                    f"{case.name} expected a multi-select question, got {output!r}"
                )
        elif case.expectation in ("plain_text", "private"):
            if not isinstance(output, str):
                raise RuntimeError(
                    f"{case.name} expected str output, got {type(output)}"
                )
        else:
            if not isinstance(output, list):
                raise RuntimeError(
                    f"{case.name} expected segment output, got {type(output)}"
                )
            if case.required_image is None:
                raise RuntimeError(f"{case.name} expected an image path requirement")
            images = [
                segment
                for segment in output
                if isinstance(segment, FileSegment)
                and isinstance(segment.data, FileData)
                and segment.data.file == case.required_image
            ]
            if not images:
                raise RuntimeError(
                    f"{case.name} expected image segment with {case.required_image}"
                )

        result_event = AgentRunResultEvent(run.result)
        count = write_event(file, count, result_event)
        if case.expect_tool is not None and case.expect_tool not in called_tools:
            raise RuntimeError(
                f"{case.name} expected the model to call {case.expect_tool!r}; "
                f"it called {sorted(called_tools) or 'nothing'}"
            )
        if case.subagents and (commission_calls < 2 or commission_results < 2):
            raise RuntimeError(
                f"subagent capture expected two commission pairs, got "
                f"calls={commission_calls}, results={commission_results}"
            )
        await conversations.record_agent_run(
            conversation,
            run_id=run.result.run_id,
            messages=run.result.new_messages(),
            name=f"{run_name}:{case.name}",
        )
    return count


def main() -> None:
    args = parser().parse_args()
    if args.private:
        cases = [
            CaptureCase(
                name="send_dm",
                file_name="inkling_send_dm.jsonl",
                prompt=SEND_DM_PROMPT,
                output_type=str,
                expectation="private",
                private=True,
                expect_tool=GatewayTool.SEND,
            ),
            CaptureCase(
                name="scheme",
                file_name="inkling_scheme.jsonl",
                prompt=SCHEME_PROMPT,
                output_type=str,
                expectation="private",
                private=True,
                expect_tool=GatewayTool.SCHEME,
            ),
        ]
    elif args.questions:
        cases = [
            CaptureCase(
                name="questions",
                file_name=args.file_name or "inkling_questions.jsonl",
                prompt=args.prompt or QUESTIONS_PROMPT,
                output_type=[str, DeferredToolRequests],
                expectation="questions",
            )
        ]
    elif args.subagents:
        cases = [
            CaptureCase(
                name="subagents",
                file_name=args.file_name or "inkling_subagents.jsonl",
                prompt=args.prompt or SUBAGENTS_PROMPT,
                output_type=str,
                expectation="plain_text",
                subagents=True,
            )
        ]
    elif args.prompt is None:
        if not DEFAULT_IMAGE.exists():
            raise FileNotFoundError(DEFAULT_IMAGE)
        cases = [
            CaptureCase(
                name="plain_text",
                file_name="inkling_text.jsonl",
                prompt=DEFAULT_PROMPT,
                output_type=str,
                expectation="plain_text",
            ),
            CaptureCase(
                name="segments_with_image",
                file_name="inkling_segments.jsonl",
                prompt=SEGMENTS_PROMPT,
                output_type=list[MessageSegment],
                expectation="segments_with_image",
                required_image=DEFAULT_IMAGE.as_posix(),
            ),
        ]
    else:
        cases = [
            CaptureCase(
                name="plain_text",
                file_name=args.file_name or "inkling_text.jsonl",
                prompt=args.prompt,
                output_type=str,
                expectation="plain_text",
            )
        ]
    case_counts = asyncio.run(
        capture(
            cases=cases,
            output_dir=args.output_dir,
            run_name=args.run_name,
            chat_id=args.chat_id,
            user_id=args.user_id,
            channel_thread_id=args.channel_thread_id,
        )
    )
    total = sum(case_counts.values())
    summary = ", ".join(f"{name}={count}" for name, count in case_counts.items())
    print(f"captured {total} events ({summary}) -> {args.output_dir}")


if __name__ == "__main__":
    main()
