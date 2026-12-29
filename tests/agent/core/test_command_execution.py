"""Command dispatch validates live metadata and owns one turn through cleanup."""

import asyncio
from collections.abc import AsyncGenerator, Sequence
from contextlib import (
    AsyncExitStack,
    aclosing,
    nullcontext,
)
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic_ai import AgentCapability, AgentRunResult, AgentRunResultEvent
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.config import OctomateConfig
from octomate.config.habitat import NativeHabitatConfig, SbxHabitatConfig
from octomate.database import async_session
from octomate.events import MessageSentEvent, ResultSegmentEvent
from octomate.managers.commands import CommandManager, ValidatedCommand
from octomate.managers.gateway import OctomateSession
from octomate.managers.invocation import Invocation
from octomate.nerve import Nerves
from octomate.schemas.commands import (
    CommandContext,
    CommandDescriptor,
    CommandError,
    CommandIntent,
    CommandOutcome,
    CommandResult,
)
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.events import MessageEvent
from octomate.schemas.segments import FileData, FileSegment, TextSegment
from octomate.schemas.thread import Thread, ThreadCommand, ThreadMessage
from octomate.schemas.user import HabitatPreferences, User, UserProfile
from octomate.schemas.volumes.storage import HostDirectory
from octomate.signals import CommandSignal
from octomate.tentacles.agent import AgentDeps
from octomate.tentacles.channel import ChannelOutput
from octomate.tentacles.deferred import DeferredSuspender
from octomate.tentacles.stream import ReactStreamEvent
from octomate.types.permissions import PermissionMode
from tentacles.codex.catalog import APP_COMMANDS
from tests.agent.core.test_command_manager import DiscoveringAgent
from tests.support.channels import FakeChannelTentacle
from tests.support.managers import RecordingSuspender, a_project, a_registry
from tests.support.nerve import kicked
from tests.support.users import a_linked_profile, a_user, an_owned_profile


@dataclass
class ExecutingAgent(DiscoveringAgent):
    intents: list[CommandIntent] = field(default_factory=list)
    receipts: list[ThreadCommand] = field(default_factory=list)
    behavior: Literal[
        "direct",
        "direct_cleanup_error",
        "empty",
        "stream",
        "stream_complete",
        "stream_raise",
        "stream_cleanup_error",
        "raise",
        "cancel",
    ] = "direct"
    stream_closed: bool = False
    suspender: DeferredSuspender | None = None
    capabilities: Sequence[AgentCapability[AgentDeps]] | None = None
    session: OctomateSession | None = None
    requires_runtime: bool = False
    prepared_invocation: Invocation | None = None
    workspace_at_cleanup: bool | None = None

    def needs_invocation(self, descriptor: CommandDescriptor) -> bool:
        return self.requires_runtime

    async def execute_command(
        self,
        context: CommandContext,
        intent: CommandIntent,
        *,
        invocation: Invocation | None,
        deferred_suspender: DeferredSuspender | None = None,
        capabilities: Sequence[AgentCapability[AgentDeps]] | None = None,
    ) -> AsyncGenerator[CommandOutcome | ReactStreamEvent[ChannelOutput]]:
        async with async_session() as session:
            self.receipts = list(await session.list(ThreadCommand, limit=None))
        self.intents.append(intent)
        self.prepared_invocation = invocation
        self.suspender = deferred_suspender
        self.capabilities = capabilities
        self.session = (
            self.octomate.gateway.get(context.conversation.id)
            if context.conversation is not None
            else None
        )
        if self.behavior == "raise":
            raise RuntimeError("private runtime details")
        if self.behavior == "cancel":
            raise asyncio.CancelledError
        if self.behavior == "empty":
            return
        if self.behavior.startswith("stream"):
            async with aclosing(self.events()) as events:
                async for event in events:
                    yield event
            return
        try:
            yield CommandResult(segments=[TextSegment(data={"text": "Done"})])
        finally:
            self.stream_closed = True
            if self.prepared_invocation is not None:
                self.workspace_at_cleanup = await asyncio.to_thread(
                    self.prepared_invocation.workspace.storage.path.is_dir
                )
            if self.behavior == "direct_cleanup_error":
                raise RuntimeError("private cleanup details")

    async def events(self) -> AsyncGenerator[ReactStreamEvent[ChannelOutput]]:
        try:
            yield MessageSentEvent(segments=[TextSegment(data={"text": "Running"})])
            if self.behavior == "stream_complete":
                return
            if self.behavior == "stream_raise":
                raise RuntimeError("private stream details")
            await asyncio.Event().wait()
        finally:
            self.stream_closed = True
            if self.prepared_invocation is not None:
                self.workspace_at_cleanup = await asyncio.to_thread(
                    self.prepared_invocation.workspace.storage.path.is_dir
                )
            if self.behavior == "stream_cleanup_error":
                raise RuntimeError("private cleanup details")


@pytest.fixture
def app() -> Octomate:
    app = Octomate(
        config=OctomateConfig(
            habitats={"native": NativeHabitatConfig(), "other": NativeHabitatConfig()}
        )
    )
    app.connect(FakeChannelTentacle(octomate=app))
    return app


@pytest.fixture
def agent(app: Octomate) -> ExecutingAgent:
    return app.connect(ExecutingAgent(octomate=app))


@pytest.fixture
async def context(
    app: Octomate, agent: ExecutingAgent, in_memory_engine: AsyncEngine
) -> CommandContext:
    user = User(username="alice")
    async with async_session() as session:
        session.add(user)
        await session.commit()
    address = ChannelAddress("im", "thread", "chat", "user", "thread")
    thread = await app.threads.ensure(address, owner_id=user.id)
    await app.threads.record_inbounds(
        [
            MessageEvent(
                tentacle_id=address.channel_tentacle_id,
                chat_type=address.chat_type,
                chat_id=address.chat_id,
                channel_thread_id=address.channel_thread_id,
                user_id=address.user_id,
                sender=await a_linked_profile(
                    app.users, address.channel_tentacle_id, address.user_id, user.id
                ),
            )
        ]
    )
    conversation = await app.conversations.ensure(thread.id, agent_tentacle_id=agent.id)
    await app.threads.record_handoff(
        thread, to_agent_tentacle_id=agent.id, to_model="test"
    )
    return CommandContext(
        agent_id=agent.id,
        user_id=user.id,
        address=address,
        cwd=(await app.workspaces.resolve(thread.id, None, user.id)).path,
        conversation=conversation,
        model="test",
        permission_mode=agent.default_permission_mode,
    )


async def test_signal_admission_rejects_a_participant_before_catalog_discovery(
    app: Octomate, agent: ExecutingAgent, context: CommandContext
) -> None:
    bob = await a_user("bob", profiles={context.address.channel_tentacle_id: "bob"})
    address = replace(context.address, user_id="bob")
    await app.threads.record_inbounds(
        [
            MessageEvent(
                tentacle_id=address.channel_tentacle_id,
                chat_type=address.chat_type,
                chat_id=address.chat_id,
                channel_thread_id=address.channel_thread_id,
                user_id="bob",
                sender=UserProfile(channel_user_id="bob", user_id=bob.id),
            )
        ]
    )
    with pytest.raises(PermissionError, match="Only the thread owner"):
        await kicked(
            app,
            CommandSignal(
                replace(context, user_id=bob.id, address=address),
                CommandIntent(command_id="skill"),
                delivery_id="foreign-command",
            ),
        )
    assert not agent.calls
    assert not agent.intents
    assert not app.gateway.sessions
    async with async_session() as session:
        assert await session.count(ThreadCommand) == 0


async def test_direct_execution_preserves_input_and_invalidates_catalogs(
    app: Octomate, agent: ExecutingAgent, context: CommandContext
) -> None:
    manager = app.commands
    agent.descriptors = {
        CommandDescriptor(
            id="skill", name="review", description="Review", accepts_attachments=True
        )
    }
    await manager.discover(agent, context)
    intent = CommandIntent(
        command_id="skill",
        arguments='  "raw argument"\n--flag=✓  ',
        attachments=[FileSegment(data=FileData(file="/resolved/input.txt"))],
    )
    async with AsyncExitStack() as stack:
        validated = await stack.enter_async_context(
            manager.validate(agent, context, intent, delivery_id="command-1")
        )
        assert isinstance(validated, ValidatedCommand)
        result = await stack.enter_async_context(
            manager.execute(agent, intent, validated, delivery_id="command-1")
        )
        assert isinstance(result, CommandResult)
        assert context.conversation is not None
        assert context.conversation.id in app.gateway.sessions
        async with manager.validate(
            agent, context, intent, delivery_id="command-1"
        ) as busy:
            assert isinstance(busy, CommandError)
            assert busy.status == "busy"
    assert agent.intents == [intent]
    assert agent.intents[0].arguments == intent.arguments
    assert len(agent.receipts) == 1
    assert agent.receipts[0].intent == intent
    assert agent.receipts[0].outcome is None
    assert agent.receipts[0].conversation_id == context.conversation.id
    recorded = await app.threads.find_message(
        agent.receipts[0].thread_id, "command-1", "inbound"
    )
    assert isinstance(recorded, ThreadCommand)
    assert recorded.outcome == result
    assert len(agent.calls) == 2
    assert not manager.catalogs
    assert not app.gateway.sessions
    assert not agent.turns
    assert not agent.turns
    assert context.cwd is not None
    assert not context.cwd.exists()


@pytest.mark.parametrize("runtime", [False, True])
async def test_execution_uses_injected_managers_with_a_separate_agent_host(
    app: Octomate, agent: ExecutingAgent, context: CommandContext, runtime: bool
) -> None:
    Octomate().connect(agent)
    agent.requires_runtime = runtime
    intent = CommandIntent(command_id="skill")
    async with AsyncExitStack() as stack:
        validated = await stack.enter_async_context(
            app.commands.validate(agent, context, intent, delivery_id="command-1")
        )
        assert isinstance(validated, ValidatedCommand)
        result = await stack.enter_async_context(
            app.commands.execute(agent, intent, validated, delivery_id="command-1")
        )
        assert isinstance(result, CommandResult)
    assert len(agent.intents) == 1
    assert (agent.prepared_invocation is not None) is runtime
    assert agent.session is None
    assert not app.gateway.sessions


async def test_validation_and_execution_share_guard_without_repeating_validation(
    app: Octomate,
    agent: ExecutingAgent,
    context: CommandContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    intent = CommandIntent(command_id="skill")
    profile_lookup = AsyncMock(wraps=app.users.profile)
    monkeypatch.setattr(app.users, "profile", profile_lookup)
    async with app.commands.validate(
        agent, context, intent, delivery_id="command-1"
    ) as validated:
        assert isinstance(validated, ValidatedCommand)
        assert context.conversation is not None
        assert validated.surface is not None
        assert validated.surface.id == context.conversation.thread_id
        assert validated.profile.user_id == context.user_id
        assert validated.descriptor.id == intent.command_id
        assert context.conversation.id in app.gateway.sessions
        assert not agent.intents
        async with async_session() as session:
            assert await session.count(ThreadCommand) == 0
        async with app.commands.validate(
            agent, context, intent, delivery_id="command-2"
        ) as busy:
            assert isinstance(busy, CommandError)
            assert busy.status == "busy"
        async with app.commands.execute(
            agent, intent, validated, delivery_id="command-1"
        ) as output:
            assert isinstance(output, CommandResult)
        assert context.conversation.id in app.gateway.sessions
    profile_lookup.assert_awaited_once()
    assert len(agent.calls) == 1
    assert agent.intents == [intent]
    assert not app.gateway.sessions


@pytest.mark.parametrize("behavior", ["direct", "direct_cleanup_error", "empty"])
async def test_direct_outcome_requires_a_result_and_successful_cleanup(
    app: Octomate,
    agent: ExecutingAgent,
    context: CommandContext,
    behavior: Literal["direct", "direct_cleanup_error", "empty"],
) -> None:
    agent.behavior = behavior
    intent = CommandIntent(command_id="skill")
    async with AsyncExitStack() as stack:
        validated = await stack.enter_async_context(
            app.commands.validate(agent, context, intent, delivery_id="command-1")
        )
        assert isinstance(validated, ValidatedCommand)
        result = await stack.enter_async_context(
            app.commands.execute(agent, intent, validated, delivery_id="command-1")
        )
        assert isinstance(result, CommandResult | CommandError)
        assert result.status == ("completed" if behavior == "direct" else "failed")
        assert agent.stream_closed is (behavior != "empty")
    assert not app.gateway.sessions
    async with app.commands.validate(
        agent, context, intent, delivery_id="command-1"
    ) as repeated:
        assert repeated == result
    assert len(agent.intents) == 1


@pytest.mark.parametrize(
    "status", ["ready", "loading", "unsupported", "unavailable", "failed"]
)
async def test_current_catalog_state_controls_execution(
    app: Octomate,
    agent: ExecutingAgent,
    context: CommandContext,
    status: Literal["ready", "loading", "unsupported", "unavailable", "failed"],
) -> None:
    manager = app.commands
    await manager.discover(agent, context)
    # The runtime removes the selected command after it was shown to the user.
    agent.descriptors.clear()
    agent.status = status
    agent.failure = status == "failed"
    async with manager.validate(
        agent, context, CommandIntent(command_id="skill"), delivery_id="command-1"
    ) as result:
        assert isinstance(result, CommandError)
        assert result.status == {"ready": "unknown", "loading": "stale"}.get(
            status, status
        )
        assert "private runtime details" not in result.message
    assert not agent.intents
    assert not app.gateway.sessions

    async with async_session() as session:
        assert await session.count(ThreadCommand) == 0


@pytest.mark.parametrize("has_conversation", [True, False])
async def test_disabled_command_is_refused_before_dispatch_or_receipt(
    app: Octomate,
    agent: ExecutingAgent,
    context: CommandContext,
    has_conversation: bool,
) -> None:
    reason = "Native review mode is not supported here yet."
    agent.descriptors = {
        CommandDescriptor(
            id="review", name="review", description="Review", unavailable_reason=reason
        )
    }
    if not has_conversation:
        context = replace(context, conversation=None)
    async with app.commands.validate(
        agent, context, CommandIntent(command_id="review"), delivery_id="disabled"
    ) as result:
        assert result == CommandError(status="unavailable", message=reason)
    assert not agent.intents
    assert not app.gateway.sessions
    async with async_session() as session:
        assert await session.count(ThreadCommand) == 0


@pytest.mark.parametrize("has_conversation", [True, False])
@pytest.mark.parametrize("command_name", ["model", "project", "task", "worktree"])
async def test_app_only_codex_commands_are_not_dispatched_or_recorded(
    app: Octomate,
    agent: ExecutingAgent,
    context: CommandContext,
    has_conversation: bool,
    command_name: str,
) -> None:
    descriptor = next(item for item in APP_COMMANDS if item.name == command_name)
    agent.descriptors = {descriptor}
    if not has_conversation:
        context = replace(context, conversation=None)
    async with app.commands.validate(
        agent,
        context,
        CommandIntent(command_id=descriptor.id),
        delivery_id="app-command",
    ) as result:
        assert descriptor.unavailable_reason is not None
        assert result == CommandError(
            status="unavailable", message=descriptor.unavailable_reason
        )
    assert not agent.intents
    async with async_session() as session:
        assert await session.count(ThreadCommand) == 0


@pytest.mark.parametrize("accepts", [None, False])
async def test_execution_requires_declared_attachment_support(
    app: Octomate, agent: ExecutingAgent, context: CommandContext, accepts: bool | None
) -> None:
    agent.descriptors = {
        CommandDescriptor(
            id="skill", name="review", description="Review", accepts_attachments=accepts
        )
    }
    intent = CommandIntent(
        command_id="skill",
        attachments=[FileSegment(data=FileData(file="/resolved/input.txt"))],
    )
    async with app.commands.validate(
        agent, context, intent, delivery_id="command-1"
    ) as result:
        assert isinstance(result, CommandError)
        assert result.status == "unsupported"
    assert not agent.intents


async def test_command_attachment_limit_applies_without_a_ledger(
    app: Octomate, agent: ExecutingAgent, context: CommandContext
) -> None:
    app.files.config.max_files_per_message = 1
    agent.descriptors = {
        CommandDescriptor(
            id="skill",
            name="review",
            description="Review",
            requires_conversation=False,
            accepts_attachments=True,
        )
    }
    intent = CommandIntent(
        command_id="skill",
        attachments=[FileSegment(data=FileData(file=name)) for name in ("a", "b")],
    )
    async with app.commands.validate(
        agent, replace(context, conversation=None), intent, delivery_id="command-1"
    ) as result:
        assert result == CommandError(status="failed", message="Too many attachments")
    assert not agent.intents


async def test_composer_execution_does_not_create_a_session(
    app: Octomate, agent: ExecutingAgent, context: CommandContext
) -> None:
    async with app.commands.validate(
        agent,
        replace(context, conversation=None),
        CommandIntent(command_id="skill"),
        delivery_id="command-1",
    ) as result:
        assert isinstance(result, CommandError)
        assert result.status == "unavailable"
    assert len(agent.calls) == 1
    assert not agent.intents
    assert not app.gateway.sessions


async def test_active_chat_turn_prevents_command_execution(
    app: Octomate, agent: ExecutingAgent, context: CommandContext
) -> None:
    assert context.conversation is not None
    session = OctomateSession(
        user_profile=an_owned_profile(),
        nerves=Nerves(),
        channel_routes={},
        current_agent_id=agent.id,
        conversation_id=context.conversation.id,
        files=app.files,
        projects=app.projects,
        threads=app.threads,
        users=app.users,
    )
    async with app.gateway.driving(session):
        async with app.commands.validate(
            agent,
            context,
            CommandIntent(command_id="skill"),
            delivery_id="command-1",
        ) as result:
            assert isinstance(result, CommandError)
            assert result.status == "busy"
        assert app.gateway.get(context.conversation.id) is session
    assert not agent.calls
    assert not agent.intents


@pytest.mark.parametrize("behavior", ["raise", "cancel"])
async def test_backend_failure_releases_guard_and_invalidates_catalog(
    app: Octomate,
    agent: ExecutingAgent,
    context: CommandContext,
    behavior: Literal["raise", "cancel"],
) -> None:
    agent.behavior = behavior
    intent = CommandIntent(command_id="skill")
    async with AsyncExitStack() as stack:
        validated = await stack.enter_async_context(
            app.commands.validate(agent, context, intent, delivery_id="command-1")
        )
        assert isinstance(validated, ValidatedCommand)
        stack.enter_context(
            pytest.raises(asyncio.CancelledError)
            if behavior == "cancel"
            else nullcontext()
        )
        result = await stack.enter_async_context(
            app.commands.execute(agent, intent, validated, delivery_id="command-1")
        )
        assert isinstance(result, CommandError)
        assert result.status == "failed"
        assert "private runtime details" not in result.message
    assert not app.gateway.sessions
    assert not app.commands.catalogs
    assert len(agent.intents) == 1

    async with app.commands.validate(
        agent, context, CommandIntent(command_id="skill"), delivery_id="command-1"
    ) as repeated:
        assert isinstance(repeated, CommandError)
        assert repeated.status == "failed"
    assert len(agent.intents) == 1


async def test_command_files_use_the_invocation_before_cleanup(
    app: Octomate,
    agent: ExecutingAgent,
    context: CommandContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent.requires_runtime = True
    agent.behavior = "stream"
    intent = CommandIntent(command_id="skill")

    async def reply() -> AsyncGenerator[ReactStreamEvent[ChannelOutput]]:
        invocation = agent.prepared_invocation
        assert invocation is not None
        (invocation.workspace.storage.path / "output.txt").write_text("command")
        file = FileSegment(data=FileData(file="output.txt"))
        yield ResultSegmentEvent(segment=file)
        yield AgentRunResultEvent(AgentRunResult[ChannelOutput]([file]))

    monkeypatch.setattr(agent, "events", reply)
    async with app.commands.validate(
        agent, context, intent, delivery_id="command-1"
    ) as validated:
        assert isinstance(validated, ValidatedCommand)
        async with app.commands.execute(
            agent, intent, validated, delivery_id="command-1"
        ) as events:
            assert not isinstance(events, CommandResult | CommandError)
            first, final = [event async for event in events]
            assert agent.prepared_invocation is not None
            source = agent.prepared_invocation.workspace.reference("output.txt")
    assert isinstance(first, ResultSegmentEvent)
    assert first.segment == FileSegment(data=source)
    assert isinstance(final, AgentRunResultEvent)
    assert final.result.output == [first.segment]


@pytest.mark.parametrize("cancel", [False, True])
async def test_stream_owns_guard_until_cleanup_and_forwards_run_hooks(
    app: Octomate, agent: ExecutingAgent, context: CommandContext, cancel: bool
) -> None:
    agent.requires_runtime = True
    agent.behavior = "stream"
    assert context.conversation is not None
    session = OctomateSession(
        user_profile=an_owned_profile(),
        nerves=Nerves(),
        channel_routes={},
        current_agent_id=agent.id,
        conversation_id=context.conversation.id,
        files=app.files,
        projects=app.projects,
        threads=app.threads,
        users=app.users,
    )
    suspender = RecordingSuspender()
    capabilities: list[AgentCapability[AgentDeps]] = []
    with pytest.raises(asyncio.CancelledError) if cancel else nullcontext():
        intent = CommandIntent(command_id="skill")
        async with AsyncExitStack() as stack:
            validated = await stack.enter_async_context(
                app.commands.validate(
                    agent, context, intent, session=session, delivery_id="command-1"
                )
            )
            assert isinstance(validated, ValidatedCommand)
            events = await stack.enter_async_context(
                app.commands.execute(
                    agent,
                    intent,
                    validated,
                    deferred_suspender=suspender,
                    capabilities=capabilities,
                    delivery_id="command-1",
                )
            )
            assert not isinstance(events, CommandResult | CommandError)
            assert isinstance(await anext(events), MessageSentEvent)
            assert not agent.stream_closed
            assert app.gateway.get(context.conversation.id) is session
            other = OctomateSession(
                user_profile=an_owned_profile(),
                nerves=Nerves(),
                channel_routes={},
                current_agent_id=agent.id,
                conversation_id=context.conversation.id,
                files=app.files,
                projects=app.projects,
                threads=app.threads,
                users=app.users,
            )
            with pytest.raises(RuntimeError, match="already has a turn"):
                app.gateway.register(other)
            if cancel:
                raise asyncio.CancelledError
    assert agent.suspender is suspender
    assert agent.capabilities is capabilities
    assert agent.stream_closed
    assert agent.prepared_invocation is not None
    assert agent.workspace_at_cleanup is True
    assert not await asyncio.to_thread(
        agent.prepared_invocation.workspace.storage.path.exists
    )
    assert not app.gateway.sessions
    assert not app.commands.catalogs

    async with app.commands.validate(
        agent, context, CommandIntent(command_id="skill"), delivery_id="command-1"
    ) as repeated:
        assert isinstance(repeated, CommandError)
        assert repeated.status == "failed"
    assert len(agent.intents) == 1


@pytest.mark.parametrize("during_probe", [False, True])
@pytest.mark.parametrize(
    "change",
    ["profile", "channel", "route", "session", "workspace", "model", "permission"],
)
async def test_execution_checks_access_and_selection_after_discovery(
    app: Octomate,
    agent: ExecutingAgent,
    context: CommandContext,
    tmp_path: Path,
    change: str,
    during_probe: bool,
) -> None:
    assert context.conversation is not None

    async def invoke() -> CommandOutcome:
        async with app.commands.validate(
            agent,
            context,
            CommandIntent(command_id="skill"),
            delivery_id="command-1",
        ) as result:
            assert isinstance(result, CommandResult | CommandError)
            return result

    task = None
    if during_probe:
        agent.release = asyncio.Event()
        task = asyncio.create_task(invoke())
        await agent.entered.wait()
    if change == "profile":
        profile = await app.users.profile("im", context.address.user_id)
        assert profile is not None
        async with async_session() as session:
            user = await session.get(User, context.user_id)
        assert user is not None
        await app.users.unlink_profile(user, profile.id)
    elif change == "channel":
        app.channels["im"].config.agents = ["other"]
    elif change == "route":
        await app.threads.record_handoff(context.address, to_agent_tentacle_id="other")
    elif change == "model":
        await app.threads.record_handoff(
            context.address, to_agent_tentacle_id=agent.id, to_model="opus"
        )
    elif change == "permission":
        agent.permission_modes = (PermissionMode(value="plan", name="Plan"),)
        await app.conversations.set_permission_mode(
            replace(context.conversation), "plan"
        )
    elif change == "workspace":
        project = a_project(tmp_path / "project", owner_id=context.user_id)
        app.workspaces.projects = await a_registry(project)
        await app.threads.bind(context.conversation.thread_id, project)
    else:
        async with async_session() as session:
            conversation = await session.get(Conversation, context.conversation.id)
            assert conversation is not None
            conversation.external_id = "replacement-session"
            await session.commit()
    if task is not None:
        assert agent.release is not None
        agent.release.set()
        result = await task
    else:
        result = await invoke()
    assert isinstance(result, CommandError)
    assert result.status == (
        "unavailable" if change in {"profile", "channel"} else "stale"
    )
    assert not agent.intents
    assert len(agent.calls) == 1
    assert not app.gateway.sessions


@pytest.mark.parametrize(
    "selection", ["user", "address", "other_surface", "missing", "subagent"]
)
async def test_execution_rejects_foreign_or_unavailable_conversations(
    app: Octomate, agent: ExecutingAgent, context: CommandContext, selection: str
) -> None:
    assert context.conversation is not None
    if selection == "user":
        other = User(username="bob")
        async with async_session() as session:
            session.add(other)
            await session.commit()
        await a_linked_profile(app.users, "im", "bob", other.id)
        context = replace(
            context, user_id=other.id, address=replace(context.address, user_id="bob")
        )
    elif selection == "address":
        context = replace(
            context, address=replace(context.address, channel_thread_id="other")
        )
    elif selection == "other_surface":
        address = replace(context.address, channel_thread_id="other")
        await app.threads.record_inbounds(
            [
                MessageEvent(
                    tentacle_id=address.channel_tentacle_id,
                    chat_id=address.chat_id,
                    chat_type=address.chat_type,
                    channel_thread_id=address.channel_thread_id,
                    user_id=address.user_id,
                    sender=UserProfile(
                        channel_user_id=address.user_id, user_id=context.user_id
                    ),
                )
            ]
        )
        context = replace(context, address=address)
    elif selection == "missing":
        context = replace(
            context,
            conversation=Conversation(
                thread_id=context.conversation.thread_id, agent_tentacle_id=agent.id
            ),
        )
    else:
        child = await app.conversations.ensure(
            context.conversation.thread_id,
            agent_tentacle_id=agent.id,
            subagent_id="child",
            parent_conversation_id=context.conversation.id,
        )
        context = replace(context, conversation=child)
    async with app.commands.validate(
        agent, context, CommandIntent(command_id="skill"), delivery_id="command-1"
    ) as result:
        assert isinstance(result, CommandError)
        assert result.status == ("stale" if selection == "subagent" else "unavailable")
    assert len(agent.calls) == 1
    assert not agent.intents


@pytest.mark.parametrize("missing_outcome", [False, True])
async def test_delivery_replay_uses_the_ledger_after_manager_recreation(
    app: Octomate, agent: ExecutingAgent, context: CommandContext, missing_outcome: bool
) -> None:
    intent = CommandIntent(command_id="skill")
    async with AsyncExitStack() as stack:
        validated = await stack.enter_async_context(
            app.commands.validate(agent, context, intent, delivery_id="command-1")
        )
        assert isinstance(validated, ValidatedCommand)
        original = await stack.enter_async_context(
            app.commands.execute(agent, intent, validated, delivery_id="command-1")
        )
        assert isinstance(original, CommandResult)
    if missing_outcome:
        async with async_session() as session:
            receipt = await session.get(ThreadCommand, agent.receipts[0].id)
            assert receipt is not None
            receipt.outcome = None
            await session.commit()
    manager = CommandManager(
        tentacles=app.tentacles,
        conversations=app.conversations,
        files=app.files,
        gateway=app.gateway,
        invocations=app.invocations,
        threads=app.threads,
        users=app.users,
        volumes=app.volumes,
        workspaces=app.workspaces,
    )
    agent.failure = True
    async with manager.validate(
        agent, context, intent, delivery_id="command-1"
    ) as repeated:
        if missing_outcome:
            assert isinstance(repeated, CommandError)
            assert "already accepted" in repeated.message
        else:
            assert repeated == original
    assert len(agent.intents) == 1
    async with async_session() as session:
        assert await session.count(ThreadCommand) == 1


async def test_concurrent_duplicate_is_busy_and_a_new_delivery_can_run(
    app: Octomate, agent: ExecutingAgent, context: CommandContext
) -> None:
    agent.release = asyncio.Event()
    intent = CommandIntent(command_id="skill")

    async def invoke(delivery_id: str) -> CommandOutcome:
        async with AsyncExitStack() as stack:
            validated = await stack.enter_async_context(
                app.commands.validate(agent, context, intent, delivery_id=delivery_id)
            )
            if isinstance(validated, ValidatedCommand):
                result = await stack.enter_async_context(
                    app.commands.execute(
                        agent, intent, validated, delivery_id=delivery_id
                    )
                )
            else:
                result = validated
            assert isinstance(result, CommandResult | CommandError)
            return result

    async with asyncio.TaskGroup() as tasks:
        first = tasks.create_task(invoke("command-1"))
        await agent.entered.wait()
        busy = await invoke("command-1")
        assert busy.status == "busy"
        agent.release.set()
    assert (await invoke("command-1")) == first.result()
    assert len(agent.intents) == 1
    assert (await invoke("command-2")).status == "completed"
    assert len(agent.intents) == 2
    async with async_session() as session:
        assert await session.count(ThreadCommand) == 2


@pytest.mark.parametrize("conflict", ["arguments", "sender", "conversation"])
async def test_delivery_id_cannot_be_reused_for_another_request(
    app: Octomate, agent: ExecutingAgent, context: CommandContext, conflict: str
) -> None:
    intent = CommandIntent(command_id="skill")
    async with AsyncExitStack() as stack:
        validated = await stack.enter_async_context(
            app.commands.validate(agent, context, intent, delivery_id="command-1")
        )
        assert isinstance(validated, ValidatedCommand)
        await stack.enter_async_context(
            app.commands.execute(agent, intent, validated, delivery_id="command-1")
        )
    other = await app.users.ensure_profile("im", UserProfile(channel_user_id="bob"))
    async with async_session() as session:
        receipt = await session.get(ThreadCommand, agent.receipts[0].id)
        assert receipt is not None
        if conflict == "sender":
            receipt.sender_id = other.id
        if conflict == "conversation":
            receipt.conversation_id = None
        await session.commit()
    if conflict == "arguments":
        intent.arguments = "a different action"
    async with app.commands.validate(
        agent, context, intent, delivery_id="command-1"
    ) as repeated:
        assert isinstance(repeated, CommandError)
        assert "another request" in repeated.message
    assert len(agent.intents) == 1


async def test_replay_still_requires_current_access(
    app: Octomate, agent: ExecutingAgent, context: CommandContext
) -> None:
    intent = CommandIntent(command_id="skill")
    async with AsyncExitStack() as stack:
        validated = await stack.enter_async_context(
            app.commands.validate(agent, context, intent, delivery_id="command-1")
        )
        assert isinstance(validated, ValidatedCommand)
        await stack.enter_async_context(
            app.commands.execute(agent, intent, validated, delivery_id="command-1")
        )
    async with async_session() as session:
        user = await session.get(User, context.user_id)
    assert user is not None
    await app.users.unlink_profile(user, agent.receipts[0].sender_id)
    async with app.commands.validate(
        agent, context, intent, delivery_id="command-1"
    ) as repeated:
        assert isinstance(repeated, CommandError)
        assert repeated.status == "unavailable"
    assert len(agent.intents) == 1


@pytest.mark.parametrize("stage", ["receipt", "outcome"])
async def test_persistence_failure_never_repeats_runtime_effects(
    app: Octomate,
    agent: ExecutingAgent,
    context: CommandContext,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
) -> None:
    intent = CommandIntent(command_id="skill")
    with monkeypatch.context() as patch:
        patch.setattr(
            app.threads,
            "store_messages" if stage == "receipt" else "record_command_outcome",
            AsyncMock(side_effect=RuntimeError("storage unavailable")),
        )
        async with AsyncExitStack() as stack:
            validated = await stack.enter_async_context(
                app.commands.validate(agent, context, intent, delivery_id="command-1")
            )
            assert isinstance(validated, ValidatedCommand)
            with pytest.raises(RuntimeError, match="storage"):
                await stack.enter_async_context(
                    app.commands.execute(
                        agent, intent, validated, delivery_id="command-1"
                    )
                )
    assert not app.gateway.sessions
    assert len(agent.intents) == (0 if stage == "receipt" else 1)
    if stage == "outcome":
        async with app.commands.validate(
            agent, context, intent, delivery_id="command-1"
        ) as repeated:
            assert isinstance(repeated, CommandError)
            assert "already accepted" in repeated.message
        assert len(agent.intents) == 1


@pytest.mark.parametrize(
    "behavior", ["stream_complete", "stream_raise", "stream_cleanup_error"]
)
async def test_stream_outcome_is_recorded_after_consumption_and_cleanup(
    app: Octomate,
    agent: ExecutingAgent,
    context: CommandContext,
    behavior: Literal["stream_complete", "stream_raise", "stream_cleanup_error"],
) -> None:
    agent.requires_runtime = True
    agent.behavior = behavior
    intent = CommandIntent(command_id="skill")
    with (
        nullcontext() if behavior == "stream_complete" else pytest.raises(RuntimeError)
    ):
        async with AsyncExitStack() as stack:
            validated = await stack.enter_async_context(
                app.commands.validate(agent, context, intent, delivery_id="command-1")
            )
            assert isinstance(validated, ValidatedCommand)
            events = await stack.enter_async_context(
                app.commands.execute(agent, intent, validated, delivery_id="command-1")
            )
            assert not isinstance(events, CommandResult | CommandError)
            if behavior == "stream_cleanup_error":
                await anext(events)
            else:
                assert len([event async for event in events]) == 1
    assert agent.stream_closed
    assert agent.prepared_invocation is not None
    assert agent.workspace_at_cleanup is True
    assert not await asyncio.to_thread(
        agent.prepared_invocation.workspace.storage.path.exists
    )
    assert not app.gateway.sessions
    assert not app.commands.catalogs
    async with app.commands.validate(
        agent, context, intent, delivery_id="command-1"
    ) as repeated:
        assert isinstance(repeated, CommandResult | CommandError)
        assert repeated.status == (
            "completed" if behavior == "stream_complete" else "failed"
        )
        if isinstance(repeated, CommandError):
            assert "private" not in repeated.message
    assert len(agent.intents) == 1


@pytest.mark.parametrize("behavior", ["direct", "stream_complete"])
async def test_recording_outcomes_does_not_mutate_the_callers_receipt(
    app: Octomate,
    agent: ExecutingAgent,
    context: CommandContext,
    monkeypatch: pytest.MonkeyPatch,
    behavior: Literal["direct", "stream_complete"],
) -> None:
    agent.behavior = behavior
    receipts: list[ThreadCommand] = []
    store = app.threads.store_messages

    async def capture(messages: list[ThreadMessage], thread: Thread) -> None:
        for message in messages:
            assert isinstance(message, ThreadCommand)
            receipts.append(message)
        await store(messages, thread)

    monkeypatch.setattr(app.threads, "store_messages", capture)
    intent = CommandIntent(command_id="skill")
    async with AsyncExitStack() as stack:
        validated = await stack.enter_async_context(
            app.commands.validate(agent, context, intent, delivery_id="command-1")
        )
        assert isinstance(validated, ValidatedCommand)
        result = await stack.enter_async_context(
            app.commands.execute(agent, intent, validated, delivery_id="command-1")
        )
        if not isinstance(result, CommandResult | CommandError):
            assert len([event async for event in result]) == 1
    assert len(receipts) == 1
    assert receipts[0].outcome is None
    async with async_session() as session:
        stored = await session.get(ThreadCommand, receipts[0].id)
        assert stored is not None
        assert isinstance(stored.outcome, CommandResult)


@pytest.mark.parametrize("behavior", ["direct", "stream_complete"])
async def test_core_keeps_command_workspace_until_adapter_cleanup(
    app: Octomate,
    agent: ExecutingAgent,
    context: CommandContext,
    behavior: Literal["direct", "stream_complete"],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent.requires_runtime = True
    agent.behavior = behavior
    selected = HabitatPreferences(name="other", mode="native")
    await app.users.update_preferences(
        context.user_id, {"agents": {agent.id: {"habitat": selected}}}
    )
    command = CommandIntent(command_id="skill")
    preferences = await app.invocations.prepare(context.user_id, {agent.id: agent}, {})
    lookup = Mock(wraps=agent.deps.providers.models)
    monkeypatch.setattr(agent.deps.providers, "models", lookup)
    async with app.commands.validate(
        agent, context, command, delivery_id="runtime-command", prepared=preferences
    ) as validated:
        assert isinstance(validated, ValidatedCommand)
        assert validated.prepared is preferences
        async with app.commands.execute(
            agent, command, validated, delivery_id="runtime-command"
        ) as result:
            lookup.assert_not_called()
            prepared = agent.prepared_invocation
            assert prepared is not None
            assert prepared.owner_id == context.user_id
            assert prepared.habitat.config is app.habitats.pool(selected.name).config
            assert prepared.habitat.mode == selected.mode
            assert context.conversation is not None
            assert prepared.thread_id == context.conversation.thread_id
            assert prepared.conversation.id == context.conversation.id
            if not isinstance(result, CommandResult | CommandError):
                assert await asyncio.to_thread(prepared.workspace.storage.path.is_dir)
                assert len([event async for event in result]) == 1
            assert agent.workspace_at_cleanup is True
            assert await asyncio.to_thread(prepared.workspace.storage.path.exists) == (
                behavior == "stream_complete"
            )
        assert not await asyncio.to_thread(prepared.workspace.storage.path.exists)
    async with app.commands.validate(
        agent, context, command, delivery_id="runtime-command"
    ) as repeated:
        assert isinstance(repeated, CommandResult)


@pytest.mark.parametrize("runtime", [False, True])
async def test_only_runtime_commands_require_a_supported_habitat(
    app: Octomate, agent: ExecutingAgent, context: CommandContext, runtime: bool
) -> None:
    agent.requires_runtime = runtime
    app.habitats.pools["native"] = replace(
        app.habitats.pool("native"),
        config=SbxHabitatConfig(image="sandbox@sha256:" + "a" * 64),
    )
    command = CommandIntent(command_id="skill")
    async with app.commands.validate(
        agent, context, command, delivery_id="habitat-policy"
    ) as validated:
        if runtime:
            assert isinstance(validated, CommandError)
            assert "requested 'native'" in validated.message
            assert context.conversation is not None
            assert (
                await app.threads.find_message(
                    context.conversation.thread_id, "habitat-policy", "inbound"
                )
                is None
            )
            assert not agent.intents
            return
        assert isinstance(validated, ValidatedCommand)
        async with app.commands.execute(
            agent, command, validated, delivery_id="habitat-policy"
        ) as result:
            assert isinstance(result, CommandResult)
    assert len(agent.intents) == 1
    assert agent.prepared_invocation is None


@pytest.mark.parametrize("behavior", ["direct", "stream_complete"])
@pytest.mark.parametrize("cancel", [False, True])
async def test_workspace_cleanup_failure_is_recorded_as_command_failure(
    app: Octomate,
    agent: ExecutingAgent,
    context: CommandContext,
    monkeypatch: pytest.MonkeyPatch,
    behavior: Literal["direct", "stream_complete"],
    cancel: bool,
) -> None:
    agent.requires_runtime = True
    agent.behavior = behavior
    discard = HostDirectory.discard
    error = asyncio.CancelledError if cancel else RuntimeError

    async def fail_cleanup(workspace: HostDirectory, *, ephemeral: bool) -> None:
        await discard(workspace, ephemeral=ephemeral)
        raise error("workspace cleanup failed")

    monkeypatch.setattr(HostDirectory, "discard", fail_cleanup)
    command = CommandIntent(command_id="skill")
    with (
        pytest.raises(error, match="workspace cleanup")
        if cancel or behavior == "stream_complete"
        else nullcontext()
    ):
        async with AsyncExitStack() as stack:
            validated = await stack.enter_async_context(
                app.commands.validate(
                    agent, context, command, delivery_id="cleanup-failure"
                )
            )
            assert isinstance(validated, ValidatedCommand)
            result = await stack.enter_async_context(
                app.commands.execute(
                    agent, command, validated, delivery_id="cleanup-failure"
                )
            )
            if isinstance(result, CommandResult | CommandError):
                assert isinstance(result, CommandError)
            else:
                assert len([event async for event in result]) == 1
    assert agent.prepared_invocation is not None
    assert agent.workspace_at_cleanup is True
    assert not await asyncio.to_thread(
        agent.prepared_invocation.workspace.storage.path.exists
    )
    async with app.commands.validate(
        agent, context, command, delivery_id="cleanup-failure"
    ) as repeated:
        assert isinstance(repeated, CommandError)
        assert repeated.status == "failed"
