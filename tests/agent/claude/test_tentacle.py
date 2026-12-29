from __future__ import annotations

import asyncio
import contextlib
import gc
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import gettempdir
from types import SimpleNamespace, TracebackType
from typing import ClassVar, Literal, cast
from unittest.mock import Mock

import anyio
import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    HookContext,
    HookInput,
    PermissionResultDeny,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolPermissionContext,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    UserPromptSubmitHookInput,
    get_session_messages,
)
from claude_agent_sdk.types import Message
from pydantic import SecretStr, TypeAdapter
from pydantic_ai import AgentRunResultEvent, BinaryContent, ToolDenied
from pydantic_ai.messages import (
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    PartStartEvent,
)
from pydantic_ai.tools import DeferredToolRequests, DeferredToolResults
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate.config.agents import ClaudeCodeConfig
from octomate.events import RunReadyEvent, SubagentSettledEvent, SubagentStartedEvent
from octomate.habitat import NativeHabitat
from octomate.managers.gateway import OctomateSession
from octomate.nerve import Nerves
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.habitat import HabitatScope
from octomate.schemas.triage import SummonDecision, TeleportDecision
from octomate.schemas.volumes.storage import HostDirectory
from octomate.telemetry import TraceEnvironment
from octomate.types.json import JsonObject
from tentacles.claude import ClaudeTentacle
from tentacles.claude import base as claude_base
from tentacles.claude import ink as claude_ink
from tentacles.claude.adapter import ClaudeRunAccumulator
from tentacles.claude.transcript import transcripts_dir
from tests.agent.claude.test_native_fork import a_native_session
from tests.support.invocations import a_native_invocation, invocation_for
from tests.support.managers import (
    FakeConversation,
    FakeConversationManager,
    RecordingSuspender,
    a_thread,
    host_with_conversations,
)
from tests.support.users import a_user, an_owned_profile

SummonDecisionAdapter = TypeAdapter(SummonDecision)

_SUMMON_OUTPUT = {
    "action": "summon",
    "reason": "needs the coder",
    "agent_id": "inkling",
    "model": "opus",
    "hint": "help with code",
    "brief": "please take over",
}

KEY = ChannelAddress(
    channel_tentacle_id="im", chat_type="dm", chat_id="alice", user_id="alice"
)


_THREAD = uuid7()


class FakeClaudeClient:
    """Stands in for `ClaudeSDKClient`: captures the options + prompt and yields
    a scripted Claude message stream (text, a tool round-trip, a final answer)."""

    last_options: object = None
    last_prompt: str | None = None
    last_transport: object = None

    def __init__(self, options: object = None, transport: object = None) -> None:
        FakeClaudeClient.last_options = options
        FakeClaudeClient.last_transport = transport

    async def __aenter__(self) -> FakeClaudeClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def get_server_info(self) -> JsonObject:
        return {
            "models": [
                {
                    "value": "a-future-model",
                    "displayName": "Future model",
                    "description": "Harness description",
                }
            ],
            "account": {"apiProvider": "firstParty"},
        }

    async def query(self, prompt: str) -> None:
        FakeClaudeClient.last_prompt = prompt

    async def interrupt(self) -> None:
        raise AssertionError("Unexpected interruption of the scripted client")

    async def receive_response(self) -> AsyncIterator[Message]:
        yield AssistantMessage(
            content=[
                TextBlock(text="reading"),
                ToolUseBlock(id="t1", name="Read", input={"file_path": "a.py"}),
            ],
            model="claude-opus-4-8",
        )
        yield UserMessage(content=[ToolResultBlock(tool_use_id="t1", content="ok")])
        yield AssistantMessage(
            content=[TextBlock(text="done")], model="claude-opus-4-8"
        )
        yield ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=1,
            session_id="sess-xyz",
            result="done",
        )


def _tentacle(
    conversations: FakeConversationManager,
    *,
    config: ClaudeCodeConfig | None = None,
) -> ClaudeTentacle:
    host = host_with_conversations(conversations=conversations)
    return ClaudeTentacle(host, config=config or ClaudeCodeConfig(), deps=host.managers)


@pytest.mark.parametrize("host_login", [False, True])
async def test_a_registered_owners_run_points_package_managers_at_their_cache(
    in_memory_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    host_login: bool,
) -> None:
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", FakeClaudeClient)
    owner = await a_user()
    tentacle = _tentacle(FakeConversationManager())
    habitat = (
        tentacle.deps.habitats.pool("native")
        .residence(HabitatScope(user_id=owner.id))
        .habitat
    )
    assert isinstance(habitat, NativeHabitat)
    if host_login:
        habitat.host_profiles = {tentacle.id: tmp_path / "custom-profile"}
    async with (
        invocation_for(
            tentacle,
            conversation_address=KEY,
            thread_id=await a_thread(),
            owner_id=owner.id,
        ) as invocation,
        tentacle.run_stream_events(
            "fix it", conversation_address=KEY, invocation=invocation, run_name="react"
        ) as stream,
    ):
        async for _ in stream:
            pass

    options = FakeClaudeClient.last_options
    assert isinstance(options, ClaudeAgentOptions)
    assert invocation.habitat.environment
    assert invocation.habitat.environment.items() <= options.env.items()
    assert invocation.tmp_dir is not None
    assert options.env["TMPDIR"] == str(invocation.tmp_dir)
    assert options.env["TMPDIR"] in options.add_dirs
    assert options.env["CLAUDE_CODE_TMPDIR"] != options.env["TMPDIR"]
    home = invocation.workspace.storage.home
    assert home is not None
    memory = home.path / ".claude/memory"
    assert memory.is_dir()
    assert invocation.home is not None
    assert options.env["HOME"] == str(invocation.home)
    if host_login:
        assert options.env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "custom-profile")
        assert options.setting_sources == ["user", "project", "local"]
    else:
        assert options.env["CLAUDE_CONFIG_DIR"] == str(invocation.home / ".claude")
        assert options.setting_sources == []
    assert "safe-mode" not in options.extra_args
    assert str(memory) in options.add_dirs
    assert invocation.habitat.mounts["environments"] is not None
    volume = invocation.workspace.storage.environments
    assert volume is not None
    assert str(invocation.habitat.path(volume)) in options.add_dirs
    assert isinstance(options.system_prompt, dict)
    assert not options.system_prompt.get("append")
    assert options.settings is not None
    settings = json.loads(options.settings)
    assert settings["autoMemoryEnabled"] is True
    assert settings["autoMemoryDirectory"] == str(memory)
    assert str(memory) in settings["sandbox"]["filesystem"]["allowRead"]
    assert str(memory) in settings["sandbox"]["filesystem"]["allowWrite"]
    assert (
        str(invocation.habitat.path(volume))
        in settings["sandbox"]["filesystem"]["allowWrite"]
    )


@pytest.mark.parametrize("instrument", [False, True])
async def test_run_stream_events_proxies_events_and_persists(
    monkeypatch: pytest.MonkeyPatch,
    instrument: bool,
) -> None:
    receive = FakeClaudeClient.receive_response

    async def initialized(client: FakeClaudeClient) -> AsyncIterator[Message]:
        yield SystemMessage(subtype="init", data={"session_id": "sess-xyz"})
        async for message in receive(client):
            yield message

    monkeypatch.setattr(FakeClaudeClient, "receive_response", initialized)
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", FakeClaudeClient)
    trace_environment = TraceEnvironment(
        "https://logfire.example/v1/traces", SecretStr("test-token")
    )
    trace_config = Mock(return_value=trace_environment)
    monkeypatch.setattr(claude_ink, "octomate_trace_environment", trace_config)
    conversations = FakeConversationManager()
    tentacle = _tentacle(conversations, config=ClaudeCodeConfig(instrument=instrument))
    # A driven turn must use the managers supplied at construction.
    for name in ("commands", "conversations", "threads", "workspaces"):
        monkeypatch.delattr(tentacle.octomate, name)

    events = []
    async with (
        invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation,
        tentacle.run_stream_events(
            "fix it", conversation_address=KEY, invocation=invocation, run_name="react"
        ) as stream,
    ):
        async for event in stream:
            events.append(event)

    # Live events proxied for the channel feelers, then a terminal result.
    assert isinstance(events[0], RunReadyEvent)
    assert sum(isinstance(event, RunReadyEvent) for event in events) == 1
    kinds = {type(e) for e in events}
    assert {PartStartEvent, FunctionToolCallEvent, FunctionToolResultEvent} <= kinds
    assert isinstance(events[-1], AgentRunResultEvent)
    assert events[-1].result.output == "done"
    assert FakeClaudeClient.last_prompt == "fix it"
    assert trace_config.call_count == int(instrument)
    options = FakeClaudeClient.last_options
    assert isinstance(options, ClaudeAgentOptions)
    if instrument:
        assert trace_environment.as_env().items() <= options.env.items()
        assert options.env["CLAUDE_CODE_ENHANCED_TELEMETRY_BETA"] == "1"
    else:
        assert "OTEL_TRACES_EXPORTER" not in options.env

    # One run persisted; the session id captured from ResultMessage is stored on
    # the conversation for resume.
    assert len(conversations.runs) == 1
    fake, _label, messages = conversations.runs[0]
    assert fake.runs[-1].context_window == 1_000_000
    assert fake.external_id == "sess-xyz"
    assert messages  # user prompt + assistant turns


async def test_closing_a_stream_closes_its_sdk_client_before_the_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed = asyncio.Event()
    waiting = asyncio.Event()
    receive_response = FakeClaudeClient.receive_response
    workspace_exit = HostDirectory.discard

    async def receive(client: FakeClaudeClient) -> AsyncIterator[Message]:
        async for message in receive_response(client):
            yield message
            await waiting.wait()

    async def close_client(
        client: FakeClaudeClient,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        closed.set()

    async def close_workspace(
        workspace: HostDirectory,
        *,
        ephemeral: bool,
    ) -> None:
        assert closed.is_set()
        await workspace_exit(workspace, ephemeral=ephemeral)

    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", FakeClaudeClient)
    monkeypatch.setattr(FakeClaudeClient, "__aexit__", close_client)
    monkeypatch.setattr(FakeClaudeClient, "receive_response", receive)
    monkeypatch.setattr(HostDirectory, "discard", close_workspace)
    tentacle = _tentacle(FakeConversationManager())
    async with (
        invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation,
        tentacle.run_stream_events(
            "work", conversation_address=KEY, invocation=invocation
        ) as stream,
    ):
        await anext(stream)
        assert not closed.is_set()
    assert closed.is_set()
    assert not tentacle.ink.live_clients


async def test_prompt_hook_identity_is_retained_on_the_driven_run(
    monkeypatch: pytest.MonkeyPatch, in_memory_engine: AsyncEngine
) -> None:
    class IdentifiedClient(FakeClaudeClient):
        async def query(self, prompt: str) -> None:
            options = self.last_options
            assert isinstance(options, ClaudeAgentOptions)
            assert options.hooks is not None
            hook_input: UserPromptSubmitHookInput = {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "sess-xyz",
                "transcript_path": "/client/transcript.jsonl",
                "cwd": "/repo",
                "prompt": prompt,
                "prompt_id": f"native-{prompt}",
            }
            callback = options.hooks["UserPromptSubmit"][0].hooks[0]
            result = await callback(hook_input, None, HookContext(signal=None))
            assert isinstance(options.system_prompt, dict)
            assert options.system_prompt.get("append") == "House rules."
            if prompt == "again":
                assert options.resume == "sess-xyz"
            assert result == {
                "hookSpecificOutput": {
                    "hookEventName": "UserPromptSubmit",
                    "additionalContext": invocation.habitat.environment_instruction,
                }
            }

    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", IdentifiedClient)
    conversations = FakeConversationManager()
    tentacle = _tentacle(conversations)
    owner = await a_user()
    async with invocation_for(
        tentacle, conversation_address=KEY, thread_id=_THREAD, owner_id=owner.id
    ) as invocation:
        for prompt in ("go", "again"):
            await tentacle.run(
                prompt,
                conversation_address=KEY,
                invocation=invocation,
                instructions="House rules.",
            )
    fake, _label, _messages = conversations.runs[0]
    assert fake.agent_tentacle_id == "claude"
    assert [run.native_session_id for run in fake.runs] == ["sess-xyz", "sess-xyz"]
    assert [run.native_turn_id for run in fake.runs] == ["native-go", "native-again"]


async def test_driven_children_keep_their_own_messages_and_spawn_calls(
    monkeypatch: pytest.MonkeyPatch,
    in_memory_engine: AsyncEngine,
) -> None:
    class WithChildren(FakeClaudeClient):
        async def receive_response(self) -> AsyncIterator[Message]:
            options = self.last_options
            assert isinstance(options, ClaudeAgentOptions)
            assert options.hooks is not None
            ids = ("first", "second")
            yield AssistantMessage(
                model="parent-model",
                content=[
                    ToolUseBlock(
                        id=key,
                        name="Agent",
                        input={
                            "prompt": f"check {key}",
                            "description": f"Review {key}",
                        },
                    )
                    for key in ids
                ],
            )
            for key in ids:
                await options.hooks["SubagentStart"][0].hooks[0](
                    {
                        "hook_event_name": "SubagentStart",
                        "cwd": "/repo",
                        "transcript_path": "main",
                        "session_id": "session",
                        "agent_id": f"child-{key}",
                        "agent_type": "Explore",
                    },
                    None,
                    HookContext(signal=None),
                )
            for key in reversed(ids):
                yield AssistantMessage(
                    model="child-model",
                    parent_tool_use_id=key,
                    content=[TextBlock(text=f"private {key}")],
                )
                await options.hooks["SubagentStop"][0].hooks[0](
                    {
                        "hook_event_name": "SubagentStop",
                        "cwd": "/repo",
                        "transcript_path": "main",
                        "session_id": "session",
                        "agent_id": f"child-{key}",
                        "agent_type": "Explore",
                        "agent_transcript_path": f"{key}.jsonl",
                        "stop_hook_active": False,
                    },
                    None,
                    HookContext(signal=None),
                )
                yield UserMessage(
                    content=[ToolResultBlock(tool_use_id=key, content="checked")],
                    tool_use_result={"agentId": f"child-{key}"},
                )
            yield ResultMessage(
                subtype="success",
                duration_ms=1,
                duration_api_ms=1,
                is_error=False,
                num_turns=1,
                session_id="session",
                result="done",
            )

    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", WithChildren)
    octomate, tentacle, _ = await a_native_session()
    thread_id = await a_thread()
    async with invocation_for(
        tentacle, conversation_address=KEY, thread_id=thread_id
    ) as invocation:
        async with tentacle.run_stream_events(
            "go", conversation_address=KEY, invocation=invocation
        ) as stream:
            events = [event async for event in stream]
    assert [
        event.invocation_id
        for event in events
        if isinstance(event, SubagentStartedEvent)
    ] == ["child-first", "child-second"]
    assert [
        event.invocation_id
        for event in events
        if isinstance(event, SubagentSettledEvent)
    ] == ["child-second", "child-first"]
    parent = await octomate.conversations.get(invocation.conversation.id)
    [parent_run] = parent.runs
    assert "private" not in str(parent_run.messages)
    children = await octomate.conversations.subagents(parent.id)
    assert {child.subagent_id for child in children} == {"child-first", "child-second"}
    for child in children:
        [run] = child.runs
        key = child.subagent_id.removeprefix("child-")
        assert child.name == f"Review {key}"
        assert (run.parent_run_id, run.parent_tool_call_id, run.model_name) == (
            parent_run.id,
            key,
            "child-model",
        )
        assert [message.message_text for message in run.messages] == [
            f"check {key}",
            f"private {key}",
        ]


@pytest.mark.parametrize(
    ("crashed", "status"), [(False, "cancelled"), (True, "failed")]
)
async def test_a_driven_subagent_left_open_settles_with_its_run(
    monkeypatch: pytest.MonkeyPatch,
    in_memory_engine: AsyncEngine,
    crashed: bool,
    status: str,
) -> None:
    class LeftOpen(FakeClaudeClient):
        async def receive_response(self) -> AsyncIterator[Message]:
            options = self.last_options
            assert isinstance(options, ClaudeAgentOptions)
            assert options.hooks is not None
            yield AssistantMessage(
                model="parent-model",
                content=[
                    ToolUseBlock(id="call", name="Agent", input={"prompt": "check"})
                ],
            )
            await options.hooks["SubagentStart"][0].hooks[0](
                {
                    "hook_event_name": "SubagentStart",
                    "cwd": "/repo",
                    "transcript_path": "main",
                    "session_id": "session",
                    "agent_id": "child",
                    "agent_type": "Explore",
                },
                None,
                HookContext(signal=None),
            )
            if crashed:
                raise RuntimeError("the CLI died")
            # An interrupt refuses the call in plain text and ends the turn with
            # no SubagentStop.
            yield UserMessage(
                content=[ToolResultBlock(tool_use_id="call", content="refused")],
                tool_use_result="User rejected tool use",
            )
            yield ResultMessage(
                subtype="error_during_execution",
                duration_ms=1,
                duration_api_ms=1,
                is_error=True,
                num_turns=1,
                session_id="session",
            )

    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", LeftOpen)
    _, tentacle, _ = await a_native_session()
    thread_id = await a_thread()
    events: list[object] = []
    async with invocation_for(
        tentacle, conversation_address=KEY, thread_id=thread_id
    ) as invocation:
        with pytest.raises(RuntimeError) if crashed else contextlib.nullcontext():
            async with tentacle.run_stream_events(
                "go", conversation_address=KEY, invocation=invocation
            ) as stream:
                async for event in stream:
                    events.append(event)
    assert [
        (event.invocation_id, event.status)
        for event in events
        if isinstance(event, SubagentSettledEvent)
    ] == [("child", status)]


async def test_a_run_addressed_by_conversation_id_lands_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The tentacle resolves the pre-ensured conversation by id — it never learns
    # why the conversation exists, only where to run.
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", FakeClaudeClient)
    conversations = FakeConversationManager()
    parent = await conversations.ensure(_THREAD, agent_tentacle_id="inkling")
    child = await conversations.ensure(
        _THREAD,
        agent_tentacle_id="claude",
        subagent_id="repo-audit",
        parent_conversation_id=parent.id,
    )
    tentacle = _tentacle(conversations)

    async with invocation_for(
        tentacle, conversation_address=KEY, thread_id=_THREAD, conversation_id=child.id
    ) as invocation:
        result = await tentacle.run(
            "audit the repo",
            conversation_address=KEY,
            invocation=invocation,
            run_name="commission",
        )

    assert result.output == "done"
    assert child.external_id == "sess-xyz"  # the hand's own resumable session
    assert child.runs  # the turn recorded into the child conversation


@pytest.mark.parametrize("external_id", [None, "resumed-session"])
@pytest.mark.parametrize("connect_fails", [False, True])
async def test_sdk_ingest_claim_brackets_client_lifetime(
    monkeypatch: pytest.MonkeyPatch,
    external_id: str | None,
    connect_fails: bool,
) -> None:
    conversations = FakeConversationManager()
    conversation = await conversations.ensure(_THREAD, agent_tentacle_id="claude")
    conversation.external_id = external_id
    tentacle = _tentacle(conversations)
    lifecycle: list[str] = []
    workspace_enter = HostDirectory.claim
    workspace_exit = HostDirectory.discard

    async def open_workspace(
        workspace: HostDirectory, *, ephemeral: bool, existing_only: bool = False
    ) -> None:
        assert tentacle.driven_sessions == {}
        lifecycle.append("workspace-enter")
        await workspace_enter(
            workspace, ephemeral=ephemeral, existing_only=existing_only
        )
        assert tentacle.driven_sessions == {}

    async def close_workspace(
        workspace: HostDirectory,
        *,
        ephemeral: bool,
    ) -> None:
        assert tentacle.driven_sessions == {}
        lifecycle.append("workspace-exit")
        await workspace_exit(workspace, ephemeral=ephemeral)

    async def enter(client: FakeClaudeClient) -> FakeClaudeClient:
        options = FakeClaudeClient.last_options
        assert isinstance(options, ClaudeAgentOptions)
        session_id = options.resume or options.session_id
        assert session_id is not None
        assert options.resume == external_id
        assert (options.session_id is None) == (external_id is not None)
        assert tentacle.driven_sessions == {session_id: 1}
        assert options.settings is not None
        temp_root = str(await anyio.Path(options.env["CLAUDE_CODE_TMPDIR"]).resolve())
        assert json.loads(options.settings) == {
            "permissions": {"blockReadsOutsideWorkingDirectories": True},
            "sandbox": {
                "enabled": True,
                "failIfUnavailable": True,
                "autoAllowBashIfSandboxed": False,
                "allowUnsandboxedCommands": False,
                "excludedCommands": [],
                "enableWeakerNestedSandbox": False,
                "filesystem": {
                    "denyRead": ["/tmp", gettempdir()],
                    "allowRead": [str(options.cwd), temp_root],
                    "allowWrite": [temp_root],
                },
            },
        }
        assert options.setting_sources == []
        assert options.extra_args == {
            "safe-mode": None,
            "thinking-display": "summarized",
        }
        assert options.strict_mcp_config is True
        assert await anyio.Path(options.env["CLAUDE_CODE_TMPDIR"]).is_dir()
        lifecycle.append("enter")
        if connect_fails:
            raise RuntimeError("SDK connect failed")
        return client

    async def leave(
        client: FakeClaudeClient,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        assert tentacle.driven_sessions
        lifecycle.append("exit")

    monkeypatch.setattr(FakeClaudeClient, "__aenter__", enter)
    monkeypatch.setattr(FakeClaudeClient, "__aexit__", leave)
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", FakeClaudeClient)
    monkeypatch.setattr(HostDirectory, "claim", open_workspace)
    monkeypatch.setattr(HostDirectory, "discard", close_workspace)

    if connect_fails:
        with pytest.raises(RuntimeError, match="SDK connect failed"):
            async with invocation_for(
                tentacle, conversation_address=KEY, thread_id=_THREAD
            ) as invocation:
                await tentacle.run(
                    "hello", conversation_address=KEY, invocation=invocation
                )
    else:
        async with (
            invocation_for(
                tentacle, conversation_address=KEY, thread_id=_THREAD
            ) as invocation,
            tentacle.run_stream_events(
                "hello", conversation_address=KEY, invocation=invocation
            ) as stream,
        ):
            async for event in stream:
                if isinstance(event, AgentRunResultEvent):
                    assert tentacle.driven_sessions == {}
                    assert lifecycle[-1] == "exit"
                else:
                    assert tentacle.driven_sessions

    assert lifecycle == (
        ["workspace-enter", "enter", "workspace-exit"]
        if connect_fails
        else ["workspace-enter", "enter", "exit", "workspace-exit"]
    )
    assert tentacle.driven_sessions == {}

    options = FakeClaudeClient.last_options
    assert isinstance(options, ClaudeAgentOptions)
    assert not await anyio.Path(options.env["CLAUDE_CODE_TMPDIR"]).exists()


async def test_instructions_land_in_the_system_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Run-level instructions (an accomplice's framing included) append to the
    # Claude Code system-prompt preset; the user prompt stays untouched.
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", FakeClaudeClient)
    conversations = FakeConversationManager()
    tentacle = _tentacle(conversations)

    async with invocation_for(
        tentacle, conversation_address=KEY, thread_id=_THREAD
    ) as invocation:
        await tentacle.run(
            "audit the repo",
            conversation_address=KEY,
            invocation=invocation,
            instructions="You are an accomplice.",
        )

    options = cast(ClaudeAgentOptions, FakeClaudeClient.last_options)
    assert options.system_prompt == {
        "type": "preset",
        "preset": "claude_code",
        "append": "You are an accomplice.",
    }
    assert FakeClaudeClient.last_prompt == "audit the repo"


async def test_a_non_interactive_run_declines_approvals_and_questions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A hand has no user: approvals and questions die instantly instead of
    # becoming cards — the same policy the native runtimes apply to their own
    # subagents.
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", FakeClaudeClient)
    conversations = FakeConversationManager()
    tentacle = _tentacle(conversations)

    async with invocation_for(
        tentacle, conversation_address=KEY, thread_id=_THREAD
    ) as invocation:
        await tentacle.run(
            "work", conversation_address=KEY, invocation=invocation, interactive=False
        )

    options = cast(ClaudeAgentOptions, FakeClaudeClient.last_options)
    assert options.can_use_tool is not None
    decision = await options.can_use_tool(
        "Bash", {}, cast(ToolPermissionContext, SimpleNamespace(tool_use_id="t1"))
    )
    assert isinstance(decision, PermissionResultDeny)
    assert "no user" in decision.message
    assert options.hooks is not None
    ask_hooks = options.hooks["PreToolUse"][0].hooks
    answer = await ask_hooks[0](
        cast(HookInput, {"tool_input": {}}), "call-1", cast(HookContext, None)
    )
    assert answer == {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "This run has no user to ask. Proceed "
            "on your best judgment and state the assumption in your report.",
        }
    }


async def test_run_resumes_prior_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", FakeClaudeClient)
    conversations = FakeConversationManager()
    conversations.store[(_THREAD, "claude", "")] = FakeConversation(
        agent_tentacle_id="claude", thread_id=_THREAD, external_id="prev-sess"
    )
    tentacle = _tentacle(conversations)

    async with invocation_for(
        tentacle, conversation_address=KEY, thread_id=_THREAD
    ) as invocation:
        result = await tentacle.run(
            "again", conversation_address=KEY, invocation=invocation
        )

    assert result.output == "done"
    options = FakeClaudeClient.last_options
    assert getattr(options, "resume", None) == "prev-sess"


class StructuredClaudeClient(FakeClaudeClient):
    """A run that returns a JSON structured result (an `output_format` run),
    e.g. Claude acting as a dispatch agent emitting a SummonDecision."""

    async def receive_response(self) -> AsyncIterator[Message]:
        yield AssistantMessage(content=[TextBlock(text="deciding")], model="m")
        yield ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=1,
            session_id="s1",
            result="",
            structured_output=_SUMMON_OUTPUT,
        )


class LiteralClaudeClient(FakeClaudeClient):
    async def receive_response(self) -> AsyncIterator[Message]:
        yield ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=1,
            session_id="literal-session",
            result="",
            structured_output="accepted",
        )


async def test_run_with_output_type_returns_structured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", StructuredClaudeClient)
    tentacle = _tentacle(FakeConversationManager())

    async with invocation_for(
        tentacle, conversation_address=KEY, thread_id=_THREAD
    ) as invocation:
        result = await tentacle.run(
            "triage this",
            conversation_address=KEY,
            invocation=invocation,
            output_type=SummonDecision,
        )

    assert isinstance(result.output, SummonDecision)
    assert result.output.action == "summon"
    assert result.output.agent_id == "inkling"
    assert getattr(StructuredClaudeClient.last_options, "output_format", None) == {
        "type": "json_schema",
        "schema": SummonDecisionAdapter.json_schema(),
    }


async def test_run_uses_literal_output_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", LiteralClaudeClient)
    tentacle = _tentacle(FakeConversationManager())

    async with invocation_for(
        tentacle, conversation_address=KEY, thread_id=_THREAD
    ) as invocation:
        result = await tentacle.run(
            "triage this",
            conversation_address=KEY,
            invocation=invocation,
            output_type=Literal["accepted"],
        )

    assert result.output == "accepted"
    assert getattr(LiteralClaudeClient.last_options, "output_format", None) == {
        "type": "json_schema",
        "schema": TypeAdapter(Literal["accepted"]).json_schema(),
    }


async def test_run_extracts_structured_candidate_from_union(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", StructuredClaudeClient)
    tentacle = _tentacle(FakeConversationManager())

    async with invocation_for(
        tentacle, conversation_address=KEY, thread_id=_THREAD
    ) as invocation:
        result = await tentacle.run(
            "triage this",
            conversation_address=KEY,
            invocation=invocation,
            output_type=SummonDecision | Literal["ignored"],
        )

    assert isinstance(result.output, SummonDecision)
    assert getattr(StructuredClaudeClient.last_options, "output_format", None) == {
        "type": "json_schema",
        "schema": TypeAdapter(SummonDecision | Literal["ignored"]).json_schema(),
    }


async def test_run_rejects_deferred_output_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", StructuredClaudeClient)
    tentacle = _tentacle(FakeConversationManager())

    with pytest.raises(ValueError, match="DeferredToolRequests"):
        async with invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation:
            await tentacle.run(
                "triage this",
                conversation_address=KEY,
                invocation=invocation,
                output_type=[SummonDecision, DeferredToolRequests],
            )


@pytest.mark.parametrize("permission_mode", [None, "plan", "bypassPermissions"])
@pytest.mark.parametrize("model", [None, "opus"])
async def test_run_honors_per_run_model(
    monkeypatch: pytest.MonkeyPatch, permission_mode: str | None, model: str | None
) -> None:
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", FakeClaudeClient)
    conversations = FakeConversationManager()
    conversations.store[(_THREAD, "claude", "")] = FakeConversation(
        agent_tentacle_id="claude", thread_id=_THREAD, permission_mode=permission_mode
    )
    tentacle = _tentacle(
        conversations,
        config=ClaudeCodeConfig(),
    )

    async with invocation_for(
        tentacle, conversation_address=KEY, thread_id=_THREAD
    ) as invocation:
        await tentacle.run(
            "hi", conversation_address=KEY, invocation=replace(invocation, model=model)
        )

    assert getattr(FakeClaudeClient.last_options, "model", None) == model
    [run] = conversations.store[(_THREAD, "claude", "")].runs
    assert run.model_name == "claude-opus-4-8"
    assert run.permission_mode == (permission_mode or tentacle.config.permission_mode)
    assert (
        getattr(FakeClaudeClient.last_options, "permission_mode", None)
        == run.permission_mode
    )


async def test_local_transport_passes_no_custom_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", FakeClaudeClient)
    tentacle = _tentacle(FakeConversationManager())

    async with invocation_for(
        tentacle, conversation_address=KEY, thread_id=_THREAD
    ) as invocation:
        await tentacle.run("hi", conversation_address=KEY, invocation=invocation)

    # Every run is local and lets the SDK build its own subprocess transport. This
    # is the guard on that: nothing here may hand the SDK a transport again while
    # a workspace is something only the local host can make.
    assert FakeClaudeClient.last_transport is None


async def test_run_tags_sdk_session_as_cli_entrypoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", FakeClaudeClient)
    monkeypatch.setenv("OCTOMATE_AUDIT_CANARY", "server-only")
    tentacle = _tentacle(FakeConversationManager())

    async with invocation_for(
        tentacle, conversation_address=KEY, thread_id=_THREAD
    ) as invocation:
        await tentacle.run("hi", conversation_address=KEY, invocation=invocation)

    options = FakeClaudeClient.last_options
    assert isinstance(options, ClaudeAgentOptions)
    assert options.env["CLAUDE_CODE_ENTRYPOINT"] == "cli"
    assert options.env["CLAUDE_CODE_ENABLE_TASKS"] == "true"
    assert options.env["CLAUDE_CODE_ENABLE_TODO_TOOLS"] == "true"
    assert options.env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"
    assert options.env["OCTOMATE_AUDIT_CANARY"] == ""


async def test_models_are_discovered_on_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", FakeClaudeClient)
    tentacle = _tentacle(FakeConversationManager())
    assert tentacle.catalog.models == {}
    async with tentacle:
        assert list(tentacle.catalog.models) == ["anthropic:a-future-model"]
        assert tentacle.runtime_model("anthropic:a-future-model") == "a-future-model"
        assert tentacle.catalog.default_model is None


class PickerClaudeClient(FakeClaudeClient):
    """Claude Code's picker as it lists it: its own names, each with the model it
    runs, two of them running the same one."""

    async def get_server_info(self) -> JsonObject:
        return {
            "models": [
                {
                    "value": "default",
                    "resolvedModel": "claude-opus-5-5",
                    "displayName": "Default (recommended)",
                    "description": "Opus 5.5 · Best for everyday, complex tasks",
                },
                {
                    "value": "opus",
                    "resolvedModel": "claude-opus-5-5",
                    "displayName": "Opus 5.5",
                    "description": "For complex work and everyday tasks",
                },
                {
                    "value": "opus[1m]",
                    "resolvedModel": "claude-opus-5-5[1m]",
                    "displayName": "Opus 5.5 (1M context)",
                },
                {
                    "value": "sonnet",
                    "resolvedModel": "claude-sonnet-5-5",
                    "displayName": "Sonnet 5.5",
                },
            ],
            "account": {"apiProvider": "firstParty"},
        }


async def test_the_catalog_names_each_model_by_what_it_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", PickerClaudeClient)
    tentacle = _tentacle(FakeConversationManager())

    async with tentacle:
        assert {
            name: tentacle.runtime_model(name) for name in tentacle.catalog.models
        } == {
            "anthropic:claude-opus-5-5": "claude-opus-5-5",
            "anthropic:claude-opus-5-5[1m]": "claude-opus-5-5[1m]",
            "anthropic:claude-sonnet-5-5": "claude-sonnet-5-5",
        }
        # Two names for one model are one entry, described by the first.
        assert tentacle.catalog.models["anthropic:claude-opus-5-5"].description == (
            "Opus 5.5 · Best for everyday, complex tasks"
        )


@pytest.mark.parametrize(
    ("name", "served"),
    [
        ("anthropic:claude-sonnet-5-5", "anthropic:claude-sonnet-5-5"),
        # A pin saved under Claude Code's own name finds what that name runs now,
        # with or without its provider, and one whose window is gone too.
        ("anthropic:default", "anthropic:claude-opus-5-5"),
        ("opus[1m]", "anthropic:claude-opus-5-5[1m]"),
        ("anthropic:sonnet[1m]", "anthropic:claude-sonnet-5-5"),
        # A transcript records the id without the window; the larger one wins.
        ("claude-opus-5-5", "anthropic:claude-opus-5-5[1m]"),
        ("claude-sonnet-5-5", "anthropic:claude-sonnet-5-5"),
        ("claude-opus-4-8", None),
        ("", None),
    ],
)
async def test_a_stored_model_name_finds_the_entry_it_means(
    monkeypatch: pytest.MonkeyPatch, name: str, served: str | None
) -> None:
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", PickerClaudeClient)
    tentacle = _tentacle(FakeConversationManager())

    async with tentacle:
        assert tentacle.catalog.resolve(name) == served


def test_build_structured_result_validates_into_model() -> None:
    accumulator = ClaudeRunAccumulator()
    accumulator.structured_output = _SUMMON_OUTPUT

    result = accumulator.build_structured_result(
        SummonDecisionAdapter, run_id="r1", conversation_id="c1"
    )

    assert isinstance(result.output, SummonDecision)
    assert result.output.action == "summon"


class GatedClaudeClient(FakeClaudeClient):
    """A client whose stream blocks mid-run until released or interrupted, so two
    runs on the same conversation can overlap deterministically (Phase 6)."""

    instances: ClassVar[list[GatedClaudeClient]] = []

    def __init__(self, options: object = None, transport: object = None) -> None:
        super().__init__(options, transport)
        self.interrupted = False
        self.released = asyncio.Event()
        GatedClaudeClient.instances.append(self)

    async def interrupt(self) -> None:
        self.interrupted = True
        self.released.set()

    async def receive_response(self) -> AsyncIterator[Message]:
        yield AssistantMessage(content=[TextBlock(text="working")], model="m")
        await self.released.wait()
        yield ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=1,
            session_id="s1",
            result="done",
        )


async def _drive(tentacle: ClaudeTentacle, prompt: str) -> None:
    async with (
        invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation,
        tentacle.run_stream_events(
            prompt, conversation_address=KEY, invocation=invocation
        ) as stream,
    ):
        async for _event in stream:
            pass


async def _spin_until(predicate: Callable[[], object]) -> None:
    for _ in range(100000):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition not reached")


async def test_new_run_interrupts_the_prior_live_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    GatedClaudeClient.instances = []
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", GatedClaudeClient)
    tentacle = _tentacle(FakeConversationManager())

    # The live map keys on the conversation, not the thread — a thread also
    # holds subagent conversations whose runs must not interrupt this one.
    conversation = await tentacle.octomate.conversations.ensure(
        _THREAD, agent_tentacle_id="claude"
    )
    first = asyncio.ensure_future(_drive(tentacle, "first"))
    await _spin_until(
        lambda: tentacle.ink.live_clients.get(conversation.id) is not None
    )
    client_a = GatedClaudeClient.instances[0]

    # A second turn on the same conversation supersedes the first: its client is
    # interrupted so the parked run unblocks and ends.
    second = asyncio.ensure_future(_drive(tentacle, "second"))
    await _spin_until(lambda: client_a.interrupted)

    # Release everything so both runs reach their terminal result.
    for instance in GatedClaudeClient.instances:
        instance.released.set()
    await asyncio.gather(first, second)

    assert client_a.interrupted
    # Both clients have closed; permission updates must not target either one.
    assert not tentacle.ink.live_clients


async def test_shutdown_interrupts_live_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    GatedClaudeClient.instances = []
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", GatedClaudeClient)
    tentacle = _tentacle(FakeConversationManager())

    conversation = await tentacle.octomate.conversations.ensure(
        _THREAD, agent_tentacle_id="claude"
    )
    run = asyncio.ensure_future(_drive(tentacle, "hi"))
    await _spin_until(
        lambda: tentacle.ink.live_clients.get(conversation.id) is not None
    )
    client = GatedClaudeClient.instances[0]

    await tentacle.__aexit__()

    assert client.interrupted
    assert len(tentacle.ink.live_clients) == 0
    await run


async def test_completed_run_releases_its_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", FakeClaudeClient)
    tentacle = _tentacle(FakeConversationManager())

    async with invocation_for(
        tentacle, conversation_address=KEY, thread_id=_THREAD
    ) as invocation:
        await tentacle.run("hi", conversation_address=KEY, invocation=invocation)

    # Weak-value map: a finished run's client is unreferenced, so its entry drops
    # on its own — no manual deregistration.
    gc.collect()
    assert len(tentacle.ink.live_clients) == 0


@pytest.mark.usefixtures("in_memory_engine")
async def test_a_registered_gateway_mounts_the_in_process_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", FakeClaudeClient)
    conversations = FakeConversationManager()
    tentacle = _tentacle(conversations)
    conversation = await tentacle.resolve_conversation(
        _THREAD, conversation_address=KEY
    )
    session = OctomateSession(
        user_profile=an_owned_profile(),
        nerves=Nerves(),
        channel_routes={},
        current_agent_id="claude",
        conversation_id=conversation.id,
        files=tentacle.deps.files,
        projects=tentacle.deps.projects,
        threads=tentacle.deps.threads,
        users=tentacle.deps.users,
    )

    async with (
        invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation,
        tentacle.octomate.gateway.driving(session),
        tentacle.run_stream_events(
            "fix it",
            conversation_address=KEY,
            invocation=invocation,
            run_name="react",
            instructions="House rules.",
        ) as stream,
    ):
        async for _ in stream:
            pass

    options = FakeClaudeClient.last_options
    assert isinstance(options, ClaudeAgentOptions)
    assert isinstance(options.mcp_servers, dict)
    server = options.mcp_servers["octomate"]
    assert server.get("type") == "sdk"
    # Ordinary MCP tools on the normal approval route: nothing is pre-allowed.
    assert options.allowed_tools == []
    # The routing contract rides the same preset append as the run instructions.
    assert isinstance(options.system_prompt, dict)
    append = options.system_prompt.get("append")
    assert isinstance(append, str)
    assert append.startswith("House rules.\n\n")
    assert "`gateway_inspect`" in append


async def test_without_the_gateway_no_server_and_no_instruction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", FakeClaudeClient)
    conversations = FakeConversationManager()
    tentacle = _tentacle(conversations)

    async with (
        invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation,
        tentacle.run_stream_events(
            "fix it", conversation_address=KEY, invocation=invocation, run_name="react"
        ) as stream,
    ):
        async for _ in stream:
            pass

    options = FakeClaudeClient.last_options
    assert isinstance(options, ClaudeAgentOptions)
    assert options.mcp_servers == {}
    assert options.system_prompt is None
    assert options.allowed_tools == []


class BindingClaudeClient(FakeClaudeClient):
    """A client whose run casts `teleport` into a project — the session records
    the decision the way the in-process tool does — and whose stream then waits to
    be interrupted, as the real CLI does."""

    session: ClassVar[OctomateSession | None] = None
    instances: ClassVar[list[BindingClaudeClient]] = []

    def __init__(self, options: object = None, transport: object = None) -> None:
        super().__init__(options, transport)
        self.interrupted = False
        self.released = asyncio.Event()
        BindingClaudeClient.instances.append(self)

    async def interrupt(self) -> None:
        self.interrupted = True
        self.released.set()

    async def receive_response(self) -> AsyncIterator[Message]:
        yield AssistantMessage(
            content=[
                TextBlock(text="binding"),
                ToolUseBlock(
                    id="t1",
                    name="mcp__octomate__gateway_teleport",
                    input={
                        "hint": "into inky",
                        "destination": asdict(KEY),
                        "new_thread": False,
                        "project": "inky",
                    },
                ),
            ],
            model="m",
        )
        assert BindingClaudeClient.session is not None
        BindingClaudeClient.session.decision = TeleportDecision(
            agent_id="claude",
            hint="into inky",
            destination=KEY,
            new_thread=False,
            project="inky",
        )
        yield UserMessage(content=[ToolResultBlock(tool_use_id="t1", content="bound")])
        await self.released.wait()
        yield ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=1,
            session_id="s1",
            result="",
        )


@pytest.mark.usefixtures("in_memory_engine")
async def test_a_teleport_mid_run_interrupts_the_turn_and_ends_it_as_a_deferral(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", BindingClaudeClient)
    BindingClaudeClient.instances = []
    conversations = FakeConversationManager()
    tentacle = _tentacle(conversations)
    conversation = await tentacle.resolve_conversation(
        _THREAD, conversation_address=KEY
    )
    session = OctomateSession(
        user_profile=an_owned_profile(),
        nerves=Nerves(),
        channel_routes={},
        current_agent_id="claude",
        conversation_id=conversation.id,
        files=tentacle.deps.files,
        projects=tentacle.deps.projects,
        threads=tentacle.deps.threads,
        users=tentacle.deps.users,
    )
    BindingClaudeClient.session = session
    suspender = RecordingSuspender(agent_tentacle_id="claude")

    events = []
    async with (
        invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation,
        tentacle.octomate.gateway.driving(session),
        tentacle.run_stream_events(
            "work on inky",
            conversation_address=KEY,
            invocation=invocation,
            run_name="react",
            deferred_suspender=suspender,
        ) as stream,
    ):
        async for event in stream:
            events.append(event)

    [client] = BindingClaudeClient.instances
    assert client.interrupted
    assert isinstance(events[-1], AgentRunResultEvent)
    output = events[-1].result.output
    assert isinstance(output, DeferredToolRequests)
    [call] = output.calls
    assert call.tool_name == "teleport"
    assert output.metadata[call.tool_call_id]["kind"] == "teleport"
    assert output.metadata[call.tool_call_id]["project"] == "inky"
    assert output.metadata[call.tool_call_id]["destination"] == asdict(KEY)
    assert output.metadata[call.tool_call_id]["new_thread"] is False
    # Suspended through the one entry the graph resumes from, and recorded as far
    # as it got.
    assert suspender.suspended == [output]
    [(fake, _label, _messages)] = conversations.runs
    assert fake.external_id == "s1"


async def test_a_resumed_run_opens_from_what_the_graph_resolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", FakeClaudeClient)
    conversations = FakeConversationManager()
    conversations.store[(_THREAD, "claude", "")] = FakeConversation(
        agent_tentacle_id="claude", thread_id=_THREAD, external_id="prev-sess"
    )
    tentacle = _tentacle(conversations)
    results = DeferredToolResults(
        calls={"call_bind": "This thread is about 'inky' now. Carry on."}
    )

    async with invocation_for(
        tentacle, conversation_address=KEY, thread_id=_THREAD
    ) as invocation:
        result = await tentacle.run(
            None,
            conversation_address=KEY,
            invocation=invocation,
            deferred_tool_results=results,
        )

    assert result.output == "done"
    # The CLI takes no tool result back: the resolution is its next prompt, on
    # the session it already has.
    assert FakeClaudeClient.last_prompt == "This thread is about 'inky' now. Carry on."
    assert getattr(FakeClaudeClient.last_options, "resume", None) == "prev-sess"


def test_a_resumed_prompt_speaks_answers_and_verdicts() -> None:
    # A batch a person came back to: their answers as they typed them, and each
    # verdict in a word — a CLI takes no tool result back, so this is its prompt.
    tentacle = _tentacle(FakeConversationManager())
    results = DeferredToolResults(
        calls={"call_question": ["yes, the second one", "and merge it"]},
        approvals={"call_rm": ToolDenied("not that directory"), "call_ls": True},
    )

    prompt = tentacle.resumed_prompt(results)

    assert prompt == (
        "yes, the second one\nand merge it\n\nDenied: not that directory\n\nApproved."
    )


async def test_relocating_a_conversation_moves_its_session_by_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Claude resumes a session only from the cwd it ran in. The graph says when
    # (a teleport landed somewhere else); this is how — by session id, since a
    # moved teleport forks the conversation and the directory it came from is not
    # on record. Nothing to move before a session exists.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "other"))
    profile = tmp_path / "custom-claude"
    source = transcripts_dir(tmp_path / "old", config_dir=profile)
    source.mkdir(parents=True)
    (source / "prev-sess.jsonl").write_text("{}\n")
    tentacle = _tentacle(FakeConversationManager())
    habitat = NativeHabitat(mode="native", host_profiles={tentacle.id: profile})
    destination = tmp_path / "new"

    for external_id in ("prev-sess", None):
        conversation = claude_base.Conversation(
            thread_id=_THREAD, agent_tentacle_id="claude", external_id=external_id
        )
        await tentacle.ink.relocate_session(
            conversation.external_id,
            cwd=destination,
            habitat=habitat,
        )

    assert (
        transcripts_dir(destination, config_dir=profile) / "prev-sess.jsonl"
    ).is_file()
    assert not (source / "prev-sess.jsonl").exists()


@pytest.mark.parametrize("same_workspace", [False, True])
async def test_claude_fork_preserves_source_and_relocates_only_the_new_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, same_workspace: bool
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    source_cwd = tmp_path / "source"
    destination = source_cwd if same_workspace else tmp_path / "destination"
    session_id, user_id, assistant_id = (str(uuid7()) for _ in range(3))
    messages: list[JsonObject] = [
        {"role": "user", "content": "remember the source"},
        {"role": "assistant", "content": [{"type": "text", "text": "remembered"}]},
    ]
    entries: list[JsonObject] = [
        {
            "type": role,
            "sessionId": session_id,
            "uuid": message_id,
            "parentUuid": parent_id,
            "cwd": str(source_cwd),
            "timestamp": "2026-01-01T00:00:00Z",
            "message": message,
        }
        for role, message_id, parent_id, message in zip(
            ("user", "assistant"),
            (user_id, assistant_id),
            (None, user_id),
            messages,
            strict=True,
        )
    ]
    source_path = transcripts_dir(source_cwd) / f"{session_id}.jsonl"
    source_path.parent.mkdir(parents=True)
    original = "".join(json.dumps(entry) + "\n" for entry in entries)
    source_path.write_text(original)
    source = claude_base.Conversation(
        thread_id=_THREAD, agent_tentacle_id="claude", external_id=session_id
    )
    tentacle = _tentacle(FakeConversationManager())

    fork_id = await tentacle.ink.fork_session(
        source.external_id,
        cwd=destination,
        habitat=a_native_invocation(source, destination).habitat,
    )
    target = claude_base.Conversation(
        thread_id=uuid7(), agent_tentacle_id="claude", external_id=fork_id
    )
    await tentacle.ink.relocate_session(
        target.external_id,
        cwd=destination,
        habitat=a_native_invocation(target, destination).habitat,
    )

    assert fork_id != session_id
    assert source.external_id == session_id
    assert source_path.read_text() == original
    fork_path = transcripts_dir(destination) / f"{fork_id}.jsonl"
    assert fork_path.is_file()
    restored = get_session_messages(fork_id, directory=str(destination))
    assert [message.message for message in restored] == messages
    assert {message.uuid for message in restored}.isdisjoint({user_id, assistant_id})
    with fork_path.open("a") as transcript:
        transcript.write('{"type":"custom-title","customTitle":"fork only"}\n')
    assert source_path.read_text() == original


@pytest.mark.parametrize("external_id", [None, ""])
async def test_claude_cannot_fork_without_a_session_id(external_id: str | None) -> None:
    source = claude_base.Conversation(
        thread_id=_THREAD, agent_tentacle_id="claude", external_id=external_id
    )
    with pytest.raises(ValueError, match="without a session id"):
        await _tentacle(FakeConversationManager()).ink.fork_session(
            source.external_id,
            cwd=Path("/new"),
            habitat=a_native_invocation(source, Path("/new")).habitat,
        )


@pytest.mark.parametrize("empty", [False, True])
async def test_ink_import_cleans_staging_after_success_or_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, empty: bool
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    session_id, message_id = str(uuid7()), str(uuid7())
    source = claude_base.Conversation(
        thread_id=_THREAD, agent_tentacle_id="claude", external_id=session_id
    )
    invocation = a_native_invocation(source, tmp_path)
    data = (
        b""
        if empty
        else (
            json.dumps(
                {
                    "type": "user",
                    "sessionId": session_id,
                    "uuid": message_id,
                    "parentUuid": None,
                    "message": {"role": "user", "content": "retained history"},
                }
            )
            + "\n"
        ).encode()
    )
    ink = claude_ink.ClaudeInk()
    if empty:
        with pytest.raises(FileNotFoundError, match="not found"):
            await ink.fork_session(
                session_id, cwd=tmp_path, habitat=invocation.habitat, transcript=data
            )
        assert list(transcripts_dir(tmp_path).glob("*.jsonl")) == []
    else:
        forked = await ink.fork_session(
            session_id, cwd=tmp_path, habitat=invocation.habitat, transcript=data
        )
        [message] = get_session_messages(forked, directory=str(tmp_path))
        assert message.message == {"role": "user", "content": "retained history"}
        assert message.uuid != message_id
        assert forked != session_id
    assert not (transcripts_dir(tmp_path) / f"{session_id}.jsonl").exists()
    assert source.external_id == session_id


async def test_inline_image_reaches_claude_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    messages: list[JsonObject] = []

    async def query(
        client: FakeClaudeClient, prompt: str | AsyncIterator[JsonObject]
    ) -> None:
        assert not isinstance(prompt, str)
        messages.extend([message async for message in prompt])

    monkeypatch.setattr(FakeClaudeClient, "query", query)
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", FakeClaudeClient)
    tentacle = _tentacle(FakeConversationManager())
    image = BinaryContent(data=b"image", media_type="image/png")
    async with invocation_for(
        tentacle, conversation_address=KEY, thread_id=_THREAD
    ) as invocation:
        result = await tentacle.run(
            ["describe", image], conversation_address=KEY, invocation=invocation
        )
    assert result.output == "done"
    assert messages == [
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {"type": "text", "text": "describe"},
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": image.base64,
                        },
                    },
                ],
            },
        }
    ]
