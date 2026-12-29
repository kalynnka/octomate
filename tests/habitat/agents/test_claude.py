"""A real SDK client drives a scripted CLI through sbx's duplex attachment."""

import asyncio
import json
import os
import sys
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from io import BytesIO
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock

import anyio
import pytest
from anyio.abc import ByteStream
from claude_agent_sdk import (
    ClaudeAgentOptions,
    PermissionResultAllow,
    ResultMessage,
    ToolPermissionContext,
    get_session_messages,
    project_key_for_directory,
)
from fastapi import UploadFile
from opentelemetry import trace
from pydantic import BaseModel, SecretStr
from pydantic_ai import AgentRunResultEvent
from pydantic_ai.messages import PartDeltaEvent
from pydantic_ai.workspaces import LocalWorkspaceBackend
from pydantic_graph import GraphRunContext
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate.config import OctomateConfig
from octomate.config.agents import ClaudeCodeConfig
from octomate.config.habitat import SbxHabitatConfig
from octomate.config.providers import ProvidersConfig
from octomate.fibers import FiberError
from octomate.habitat import HabitatError, ManagedHabitat
from octomate.habitat.base import ProxidCredential
from octomate.habitat.reh.client import RehClient
from octomate.habitat.sbx import SbxHabitat
from octomate.managers.habitat import HabitatPool
from octomate.nerve import Nerve
from octomate.reflex.nodes.teleport import Teleport
from octomate.reflex.state import ReflexDeps, ReflexState, ResponseTarget
from octomate.reflex.suspender import TeleportRequest
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.events import MessageEvent
from octomate.schemas.habitat import InvocationScope
from octomate.schemas.thread import ThreadKey
from octomate.schemas.volumes import Volume
from octomate.telemetry import TraceEnvironment
from octomate.types.json import JsonObject
from tentacles.claude import ClaudeTentacle
from tentacles.claude import ink as claude_ink
from tentacles.claude.adapter import ClaudeRunAccumulator
from tentacles.claude.transport import HabitatTransport
from tests.agent.claude.test_native_fork import a_native_session
from tests.habitat.test_contracts import IMAGE
from tests.support.channels import FakeChannelTentacle
from tests.support.invocations import invocation_for, prepare_mounts
from tests.support.managers import (
    FakeConversationManager,
    a_thread,
    a_workspace_manager,
    host_with_conversations,
)
from tests.support.users import a_user, auth_config


class ProcessInfo(BaseModel):
    pid: int
    argv: list[str]
    cwd: str
    config: str | None
    environment: dict[str, str] = {}


@pytest.fixture
def options(tmp_path: Path) -> ClaudeAgentOptions:
    cli = tmp_path / "claude"
    cli.write_text(
        f"#!{sys.executable}\n"
        + Path(__file__)
        .parents[2]
        .joinpath("agent/claude/fixtures/stdio_cli.py")
        .read_text()
    )
    cli.chmod(0o700)
    return ClaudeAgentOptions(
        cli_path=cli,
        cwd=tmp_path,
        model="scripted",
        include_partial_messages=True,
        env={"CLAUDE_TEST_LOG": str(tmp_path / "protocol.jsonl")},
    )


@pytest.fixture
def executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command_client: RehClient
) -> Path:
    """Isolate harness protocol tests from the separately tested REH launcher."""
    monkeypatch.setattr(ManagedHabitat, "resident", SbxHabitat.bootstrap)
    monkeypatch.setattr(SbxHabitat, "rpc", AsyncMock(return_value=command_client))

    async def realpath(self: SbxHabitat, path: str) -> str:
        return await LocalWorkspaceBackend(self.host_path).realpath(path)

    monkeypatch.setattr(SbxHabitat, "realpath", realpath)

    monkeypatch.setattr(SbxHabitat, "workspace_backend", LocalWorkspaceBackend)
    executable = tmp_path / "sbx"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "args = sys.argv[1:]\n"
        "assert args[:2] == ['--debug=false', 'exec']\n"
        "assert not os.isatty(0) and not os.isatty(1)\n"
        "assert 'OCTOMATE_DB_URL' not in os.environ\n"
        "assert 'ANTHROPIC_API_KEY' not in os.environ\n"
        "index = 2\n"
        "while args[index].startswith('--'):\n"
        "    key, _, value = args[index].partition('=')\n"
        "    if key == '--env':\n"
        "        name, _, content = value.partition('=')\n"
        "        os.environ[name] = content\n"
        "    elif key == '--workdir':\n"
        "        os.chdir(value)\n"
        "    index += 1\n"
        "command = args[index + 1:]\n"
        "os.execvpe(command[0], command, os.environ)\n"
    )
    executable.chmod(0o700)
    return executable


async def test_native_fork_sends_the_completed_turn_into_the_guest(
    in_memory_engine: AsyncEngine,
    executable: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core, agent, sender = await a_native_session(
        habitat=SbxHabitatConfig(image=IMAGE, executable=str(executable))
    )
    assert sender.user_id is not None
    monkeypatch.setattr(SbxHabitat, "prepare", prepare_mounts)
    guest = tmp_path / "guest"
    (guest / "tree").mkdir(parents=True)

    def guest_path(_habitat: SbxHabitat, volume: Volume) -> PurePosixPath:
        assert volume.usage is not None
        return PurePosixPath(guest / ("home" if volume.is_profile else volume.usage))

    monkeypatch.setattr(SbxHabitat, "path", guest_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "core-claude"))
    thread = await core.threads.ensure(
        ThreadKey(
            channel_tentacle_id="claude",
            chat_type="thread",
            chat_id="lu",
            channel_thread_id="source",
        ),
        native=True,
    )
    await core.threads.record_inbounds(
        [
            MessageEvent(
                tentacle_id="claude",
                chat_type="thread",
                chat_id="lu",
                channel_thread_id="source",
                user_id=sender.channel_user_id,
                sender=sender,
            )
        ]
    )
    source = await core.conversations.ensure(thread.id, agent_tentacle_id=agent.id)
    session = str(uuid7())
    await core.conversations.set_external_id(source, session)
    source = await core.conversations.get(source.id)
    first = {
        "type": "user",
        "uuid": str(uuid7()),
        "sessionId": session,
        "parentUuid": None,
        "message": {"role": "user", "content": "complete"},
    }
    last = {
        **first,
        "uuid": str(uuid7()),
        "parentUuid": first["uuid"],
        "message": {"role": "user", "content": "pending"},
    }
    complete = (json.dumps(first) + "\n").encode()
    await core.conversations.record_external_run(
        source, str(uuid7()), [], native_session_id=session, end_offset=len(complete)
    )
    await core.conversations.store_transcript(
        UploadFile(
            BytesIO(complete + (json.dumps(last) + "\n").encode()),
            filename=f"{session}.jsonl",
        ),
        0,
        conversation=source,
        owner_id=sender.user_id,
    )
    try:
        landed = await core.threads.fork(
            agent,
            source,
            ThreadKey(
                channel_tentacle_id="trunkline",
                chat_type="thread",
                chat_id="lu",
                channel_thread_id="landing",
            ),
            sender=sender,
            conversations=core.conversations,
            workspaces=core.workspaces,
            invocations=core.invocations,
            prepared=await core.invocations.prepare(
                sender.user_id, {agent.id: agent}, {}
            ),
        )
    finally:
        await core.habitats.close()

    [target] = await core.conversations.for_thread(landed.id)
    assert target.external_id is not None
    assert target.external_id != session
    project = (
        guest
        / "home"
        / ".claude"
        / "projects"
        / project_key_for_directory(guest / "tree")
    )
    [forked] = project.glob("*.jsonl")
    assert forked.stem == target.external_id
    messages = [
        row
        for row in map(json.loads, forked.read_bytes().splitlines())
        if row["type"] == "user"
    ]
    assert [row["message"] for row in messages] == [first["message"]]
    assert messages[0]["uuid"] != first["uuid"]
    assert not (tmp_path / "core-claude").exists()


@pytest.mark.parametrize("new_thread", [False, True])
async def test_driven_teleport_forks_the_guest_session(
    in_memory_engine: AsyncEngine,
    executable: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    new_thread: bool,
) -> None:
    core, agent, sender = await a_native_session(
        habitat=SbxHabitatConfig(image=IMAGE, executable=str(executable))
    )
    assert sender.user_id is not None
    channel = core.connect(FakeChannelTentacle(octomate=core))
    sender.channel_tentacle_id = channel.id
    address = ChannelAddress(channel.id, "dm", "lu", "lu")
    origin = ResponseTarget(channel_id=channel.id, address=address)
    thread = await core.threads.ensure(address, owner_id=sender.user_id)
    source = await core.conversations.ensure(thread.id, agent_tentacle_id=agent.id)
    session_id = str(uuid7())
    await core.conversations.set_external_id(source, session_id)
    source = await core.conversations.get(source.id)
    monkeypatch.setattr(SbxHabitat, "prepare", prepare_mounts)
    monkeypatch.setattr(SbxHabitat, "stop", AsyncMock())
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "empty-core"))

    def guest_path(_habitat: SbxHabitat, volume: Volume) -> PurePosixPath:
        assert volume.usage is not None
        return PurePosixPath(
            tmp_path / "guest" / ("home" if volume.is_profile else volume.usage)
        )

    monkeypatch.setattr(SbxHabitat, "path", guest_path)
    guest = tmp_path / "guest"
    (guest / "tree").mkdir(parents=True)
    projects = guest / "home" / ".claude" / "projects"
    previous = projects / project_key_for_directory(guest / "previous")
    previous.mkdir(parents=True)
    transcript = previous / f"{session_id}.jsonl"
    row = {
        "type": "user",
        "sessionId": session_id,
        "uuid": str(uuid7()),
        "parentUuid": None,
        "message": {"role": "user", "content": "guest history"},
    }
    data = (json.dumps(row) + "\n").encode()
    transcript.write_bytes(data)
    retained = await core.conversations.store_transcript(
        UploadFile(BytesIO(data), filename=transcript.name),
        0,
        conversation=source,
        owner_id=sender.user_id,
    )
    state = ReflexState(
        thread=thread, source_target=origin, target=origin, user_profile=sender
    )
    state.owner_id = sender.user_id
    state.preferences = await core.invocations.prepare(None, core.agents, {})
    node = Teleport(
        TeleportRequest(
            hint="move",
            tool_call_id=None,
            destination=address,
            new_thread=new_thread,
            resume=True,
        ),
        origin,
        agent.id,
    )
    try:
        async with core.nerves.events.publish(address) as impulses:
            deps = ReflexDeps(
                tentacles=core.tentacles,
                action_manager=core.deferred_actions,
                conversation_manager=core.conversations,
                files=core.files,
                gateway=core.gateway,
                invocations=core.invocations,
                projects=core.projects,
                thread_manager=core.threads,
                users=core.users,
                workspaces=core.workspaces,
                impulses=impulses,
            )
            await node.run(GraphRunContext(state=state, deps=deps))
    finally:
        await core.habitats.close()
    assert state.thread is not None
    landed = await core.conversations.ensure(
        state.thread.id, agent_tentacle_id=agent.id
    )
    assert (landed.id != source.id) == new_thread
    assert landed.external_id != session_id
    assert landed.transcript_file_id is None
    forked = (
        projects
        / project_key_for_directory(guest / "tree")
        / f"{landed.external_id}.jsonl"
    )
    assert landed.external_id is not None
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(guest / "home" / ".claude"))
    [message] = get_session_messages(landed.external_id, directory=str(guest / "tree"))
    assert message.message == row["message"]
    assert message.uuid != row["uuid"]
    uploaded = await core.conversations.store_transcript(
        UploadFile(BytesIO(forked.read_bytes()), filename=forked.name),
        0,
        conversation=landed,
        owner_id=sender.user_id,
    )
    assert uploaded.id != retained.id
    assert transcript.read_bytes() == data
    assert await core.files.read(retained.id, owner_id=sender.user_id) == data
    if new_thread:
        original = await core.conversations.get(source.id)
        assert original.external_id == session_id
        assert original.transcript_file_id == retained.id
    assert not (tmp_path / "empty-core").exists()


@pytest.fixture
def pool(executable: Path) -> HabitatPool:
    workspaces = a_workspace_manager()
    return HabitatPool(
        name="default",
        config=SbxHabitatConfig(executable=str(executable), image=IMAGE),
        nerve=Nerve(),
        volumes=workspaces.volumes,
    )


@pytest.fixture
def scope(pool: HabitatPool, monkeypatch: pytest.MonkeyPatch) -> InvocationScope:
    scope = InvocationScope(user_id=uuid7(), conversation_id=uuid7())
    habitat = pool.residence(scope).habitat
    monkeypatch.setattr(habitat, "prepare", AsyncMock())
    monkeypatch.setattr(habitat, "stop", AsyncMock())
    return scope


async def test_native_events_approval_and_controls_share_the_connection(
    pool: HabitatPool,
    scope: InvocationScope,
    options: ClaudeAgentOptions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    habitat = pool.residence(scope).habitat
    assert isinstance(habitat, ManagedHabitat)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "must-stay-on-host")
    asked, answer = asyncio.Event(), asyncio.Event()

    async def approve(
        tool: str, arguments: JsonObject, context: ToolPermissionContext
    ) -> PermissionResultAllow:
        assert tool == "Bash"
        assert context.tool_use_id == "tool-1"
        assert arguments == {"command": "printf approved"}
        asked.set()
        await answer.wait()
        return PermissionResultAllow(updated_input=arguments)

    options.can_use_tool = approve
    accumulator = ClaudeRunAccumulator()
    accumulator.begin("Run the tool")
    deltas: list[str] = []
    try:
        async with (
            pool.enter(scope, uuid7()) as residence,
            HabitatTransport.client(habitat, options) as client,
        ):
            assert len(residence.invocations) == 1
            assert await client.get_server_info() == {"commands": [], "models": []}
            await client.query("Run the tool")
            async with asyncio.timeout(5):
                await asked.wait()
                await client.set_permission_mode("default")
                answer.set()
                async for message in client.receive_response():
                    for event in accumulator.consume(message):
                        if isinstance(event, PartDeltaEvent):
                            deltas.append(str(event.delta))
            assert accumulator.result_text == "Approved"
            assert deltas
    finally:
        await pool.close()
    assert not pool.residence(scope).invocations
    log = await anyio.Path(options.env["CLAUDE_TEST_LOG"]).read_text()
    info = ProcessInfo.model_validate_json(log.splitlines()[0])
    assert "--permission-prompt-tool=stdio" in info.argv
    assert options.permission_prompt_tool_name is None
    assert '"type": "control_response"' in log
    with pytest.raises(ProcessLookupError):
        os.kill(info.pid, 0)


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("client_app", [None, "octomate/test", ""])
async def test_transport_preserves_sdk_environment_and_stderr(
    pool: HabitatPool,
    scope: InvocationScope,
    options: ClaudeAgentOptions,
    explicit: bool,
    client_app: str | None,
) -> None:
    habitat = pool.residence(scope).habitat
    assert isinstance(habitat, ManagedHabitat)
    options.client_app = client_app
    options.enable_file_checkpointing = True
    options.env.update(
        CLAUDE_TEST_STDERR="first diagnostic  \n\nsecond diagnostic",
        CLAUDE_CODE_ENTRYPOINT="cli",
        CLAUDE_AGENT_SDK_VERSION="ignored",
        CLAUDE_AGENT_SDK_CLIENT_APP="from-env",
        CLAUDE_AGENT_SDK_DERIVED_CLIENT_APP="outer-session",
    )
    if explicit:
        options.env.update(
            TRACEPARENT="explicit-parent",
            TRACESTATE="explicit-state",
            CLAUDE_CODE_SDK_READS_SESSION_STATE="0",
        )
    stderr: list[str] = []
    options.stderr = stderr.append
    span = trace.NonRecordingSpan(
        trace.SpanContext(
            trace_id=1,
            span_id=2,
            is_remote=False,
            trace_flags=trace.TraceFlags(1),
        )
    )
    try:
        with trace.use_span(span):
            async with (
                pool.enter(scope, uuid7()),
                HabitatTransport.client(habitat, options),
            ):
                pass
    finally:
        await pool.close()
    info = ProcessInfo.model_validate_json(
        (await anyio.Path(options.env["CLAUDE_TEST_LOG"]).read_text()).splitlines()[0]
    )
    env = info.environment
    assert env["PWD"] == str(options.cwd)
    assert env["CLAUDE_CODE_ENTRYPOINT"] == "cli"
    assert env["CLAUDE_AGENT_SDK_VERSION"] != "ignored"
    assert env["CLAUDE_CODE_ENABLE_SDK_FILE_CHECKPOINTING"] == "true"
    assert env["CLAUDE_CODE_SDK_READS_SESSION_STATE"] == "1"
    assert env["CLAUDE_AGENT_SDK_CLIENT_APP"] == (
        "from-env" if client_app is None else client_app
    )
    assert "CLAUDE_AGENT_SDK_DERIVED_CLIENT_APP" not in env
    assert stderr == ["first diagnostic", "second diagnostic"]
    if explicit:
        assert env["TRACEPARENT"] == "explicit-parent"
        assert env["TRACESTATE"] == "explicit-state"
    else:
        assert (
            env["TRACEPARENT"]
            == "00-00000000000000000000000000000001-0000000000000002-01"
        )


@pytest.mark.parametrize("delay", ["0", "0.2"])
async def test_nonzero_exit_after_protocol_eof_is_reported(
    pool: HabitatPool,
    scope: InvocationScope,
    options: ClaudeAgentOptions,
    caplog: pytest.LogCaptureFixture,
    delay: str,
) -> None:
    habitat = pool.residence(scope).habitat
    assert isinstance(habitat, ManagedHabitat)
    options.env.update(
        CLAUDE_TEST_EXIT_CODE="7",
        CLAUDE_TEST_EXIT_DELAY=delay,
        CLAUDE_TEST_STDERR="upload failed",
    )
    try:
        with pytest.raises(HabitatError, match="exit 7"):
            async with (
                pool.enter(scope, uuid7()),
                HabitatTransport.client(habitat, options),
            ):
                pass
    finally:
        await pool.close()
    assert "upload failed" in caplog.text


@pytest.mark.parametrize(
    ("frame", "reason"),
    [
        (b'{"token": "secret"}\n', "size limit"),
        (b'"secret"\n', "Invalid"),
        (b"secret", "Incomplete"),
        (b"\xff\n", "Invalid"),
    ],
)
async def test_invalid_frames_fail_without_echoing_payloads(
    frame: bytes, reason: str
) -> None:
    stream = AsyncMock(spec=ByteStream)
    stream.receive.side_effect = [frame, anyio.EndOfStream]
    transport = HabitatTransport(stream, max_frame_bytes=10)
    with pytest.raises(FiberError, match=reason) as error:
        await anext(transport.read_messages())
    assert "secret" not in str(error.value)
    await transport.close()
    stream.aclose.assert_awaited_once()


async def test_initialization_failure_releases_process_and_lease(
    pool: HabitatPool, scope: InvocationScope, options: ClaudeAgentOptions
) -> None:
    habitat = pool.residence(scope).habitat
    assert isinstance(habitat, ManagedHabitat)
    options.env["CLAUDE_TEST_FAIL_INIT"] = "1"
    try:
        async with asyncio.timeout(5):
            with pytest.raises(FiberError, match="stream closed"):
                async with (
                    pool.enter(scope, uuid7()),
                    HabitatTransport.client(habitat, options),
                ):
                    pytest.fail("The CLI exited before initialization")
    finally:
        await pool.close()
    assert not pool.residence(scope).invocations
    info = ProcessInfo.model_validate_json(
        (await anyio.Path(options.env["CLAUDE_TEST_LOG"]).read_text()).splitlines()[0]
    )
    with pytest.raises(ProcessLookupError):
        os.kill(info.pid, 0)


async def test_end_input_allows_the_peer_to_finish_its_output() -> None:
    stream = AsyncMock(spec=ByteStream)
    stream.receive.side_effect = [b'{"type":"result"}\n', anyio.EndOfStream]
    transport = HabitatTransport(stream)
    await transport.connect()
    assert transport.is_ready()
    await transport.end_input()
    stream.send_eof.assert_awaited_once()
    assert [frame async for frame in transport.read_messages()] == [{"type": "result"}]
    await transport.close()
    assert not transport.is_ready()


@pytest.mark.parametrize("cancel_task", [False, True])
async def test_client_exit_waits_for_reader_completion_and_remains_cancellable(
    pool: HabitatPool,
    scope: InvocationScope,
    options: ClaudeAgentOptions,
    monkeypatch: pytest.MonkeyPatch,
    cancel_task: bool,
) -> None:
    habitat = pool.residence(scope).habitat
    assert isinstance(habitat, ManagedHabitat)
    at_eof, finish, reader_stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()
    cancel_scope = anyio.CancelScope()
    read_messages = HabitatTransport.read_messages

    async def read_until_released(
        transport: HabitatTransport,
    ) -> AsyncGenerator[JsonObject]:
        try:
            async for message in read_messages(transport):
                yield message
            at_eof.set()
            await finish.wait()
        finally:
            reader_stopped.set()

    monkeypatch.setattr(HabitatTransport, "read_messages", read_until_released)

    async def run() -> None:
        with cancel_scope:
            async with (
                pool.enter(scope, uuid7()),
                HabitatTransport.client(habitat, options) as client,
            ):
                assert await client.get_server_info() == {"commands": [], "models": []}

    try:
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            task = tasks.create_task(run())
            await at_eof.wait()
            assert not task.done()
            assert not reader_stopped.is_set()
            assert len(pool.residence(scope).invocations) == 1
            if cancel_task:
                cancel_scope.cancel()
            else:
                finish.set()
            await task
    finally:
        await pool.close()
    assert reader_stopped.is_set()
    assert not pool.residence(scope).invocations
    info = ProcessInfo.model_validate_json(
        (await anyio.Path(options.env["CLAUDE_TEST_LOG"]).read_text()).splitlines()[0]
    )
    with pytest.raises(ProcessLookupError):
        os.kill(info.pid, 0)


@pytest.mark.parametrize("cancel_task", [False, True])
async def test_interrupt_and_cancellation_release_process_and_lease(
    pool: HabitatPool,
    scope: InvocationScope,
    options: ClaudeAgentOptions,
    cancel_task: bool,
) -> None:
    habitat = pool.residence(scope).habitat
    assert isinstance(habitat, ManagedHabitat)
    asked = asyncio.Event()

    async def approve(
        tool: str, arguments: JsonObject, context: ToolPermissionContext
    ) -> PermissionResultAllow:
        asked.set()
        await asyncio.Future[None]()
        return PermissionResultAllow()

    options.can_use_tool = approve

    async def run() -> None:
        async with (
            pool.enter(scope, uuid7()),
            HabitatTransport.client(habitat, options) as client,
        ):
            await client.query("Wait for approval")
            await asked.wait()
            if cancel_task:
                await asyncio.Future[None]()
            await client.interrupt()
            messages = [message async for message in client.receive_response()]
            assert isinstance(messages[-1], ResultMessage)
            assert messages[-1].result == "Interrupted"

    try:
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            task = tasks.create_task(run())
            await asked.wait()
            if cancel_task:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                await task
    finally:
        await pool.close()
    assert not pool.residence(scope).invocations
    info = ProcessInfo.model_validate_json(
        (await anyio.Path(options.env["CLAUDE_TEST_LOG"]).read_text()).splitlines()[0]
    )
    with pytest.raises(ProcessLookupError):
        os.kill(info.pid, 0)


async def test_a_driven_turn_runs_inside_the_owners_sandbox(
    in_memory_engine: AsyncEngine,
    executable: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exporter = TraceEnvironment("https://example.org/traces", SecretStr("test-token"))
    monkeypatch.setattr(claude_ink, "octomate_trace_environment", lambda: exporter)
    log = tmp_path / "protocol.jsonl"
    cli = tmp_path / "claude"
    cli.write_text(
        f"#!{sys.executable}\n"
        f"import os\nos.environ['CLAUDE_TEST_LOG'] = {str(log)!r}\n"
        + Path(__file__)
        .parents[2]
        .joinpath("agent/claude/fixtures/stdio_cli.py")
        .read_text()
    )
    cli.chmod(0o700)
    resident = SbxHabitat.resident
    executions: list[tuple[str, ...]] = []

    @asynccontextmanager
    async def capture_execution(
        habitat: SbxHabitat,
        *command: str,
        workdir: str,
        env: dict[str, str] | None = None,
        stderr: Callable[[str], None] | None = None,
        credential: ProxidCredential | None = None,
    ) -> AsyncGenerator[ByteStream]:
        if command[0] != "python":
            assert env is not None
            assert "OCTOMATE_CLI_URL" not in env
            assert "OCTOMATE_CLI_TOKEN" not in env
            assert exporter.as_env().keys().isdisjoint(env)
            assert "CLAUDE_CODE_ENABLE_TELEMETRY" not in env
            if len(executions) == 1:
                assert credential is not None
                assert credential.key.get_secret_value() == "synthetic-private"
                assert env["ANTHROPIC_API_KEY"] == credential.placeholder
                assert env["ANTHROPIC_BASE_URL"] == "https://example.org/claude"
                assert "synthetic-private" not in repr((command, env, credential))
                assert "--setting-sources=" in command
            else:
                assert credential is None
                assert "--setting-sources=user,project,local" in command
            executions.append(command)
        async with resident(
            habitat, *command, workdir=workdir, env=env, stderr=stderr
        ) as stream:
            yield stream

    monkeypatch.setattr(SbxHabitat, "resident", capture_execution)
    # The guest finds `claude` on its own path; the stand-in sbx shares the host's.
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(
        SbxHabitat, "path", lambda habitat, volume: PurePosixPath(volume.path)
    )
    monkeypatch.setattr(SbxHabitat, "prepare", prepare_mounts)
    monkeypatch.setattr(SbxHabitat, "stop", AsyncMock())
    host = host_with_conversations(
        config=OctomateConfig(
            auth=auth_config(),
            providers=ProvidersConfig.model_validate(
                [
                    {
                        "type": "anthropic",
                        "name": "team",
                        "api_key": "synthetic-private",
                        "base_url": "https://example.org/claude/",
                    }
                ]
            ),
        ),
        conversations=FakeConversationManager(),
    )
    host.habitats.pools["native"] = replace(
        host.habitats.pool("native"),
        config=SbxHabitatConfig(executable=str(executable), image=IMAGE),
    )
    tentacle = ClaudeTentacle(
        host, config=ClaudeCodeConfig(instrument=True), deps=host.managers
    )
    owner = await a_user()
    address = ChannelAddress(
        channel_tentacle_id="im", chat_type="dm", chat_id="alice", user_id="alice"
    )
    results: list[AgentRunResultEvent] = []
    try:
        async with (
            asyncio.timeout(10),
            invocation_for(
                tentacle,
                conversation_address=address,
                thread_id=await a_thread(),
                owner_id=owner.id,
            ) as invocation,
            # The scripted CLI asks to use a tool; with no user to ask, the
            # run declines over the same connection and the turn finishes.
            tentacle.run_stream_events(
                "Run the tool",
                conversation_address=address,
                invocation=invocation,
                run_name="react",
                interactive=False,
            ) as stream,
        ):
            results = [
                event
                async for event in stream
                if isinstance(event, AgentRunResultEvent)
            ]
            assert isinstance(invocation.habitat, SbxHabitat)
            assert host.habitats.pool("native").residences[owner.id].invocations == {
                invocation.id
            }
        info = ProcessInfo.model_validate_json(
            (await anyio.Path(log).read_text()).splitlines()[0]
        )
        assert info.config is not None
        memory_dir = str(PurePosixPath(info.config) / "memory")
        await host.users.update_preferences(
            owner.id, {"agents": {tentacle.id: {"provider": "team"}}}
        )
        for caller in (owner, await a_user("bob")):
            async with invocation_for(
                tentacle,
                conversation_address=address,
                thread_id=await a_thread(f"later-{caller.id}"),
                owner_id=caller.id,
            ) as later:
                await tentacle.run(
                    "Run the tool",
                    conversation_address=address,
                    invocation=later,
                    interactive=False,
                )
                assert later.cwd != invocation.cwd
            command = executions[-1]
            later_settings = json.loads(command[command.index("--settings") + 1])
            assert (later_settings["autoMemoryDirectory"] == memory_dir) == (
                caller.id == owner.id
            )
    finally:
        await tentacle.revoke_runtime_keys()
        await host.habitats.close()
    assert [event.result.output for event in results] == ["Approved"]
    stored = await tentacle.deps.conversations.get(invocation.conversation.id)
    assert stored.external_id == "scripted-session"
    assert len(executions) == 3
    assert executions[0][0] == "claude"
    assert not host.habitats.pool("native").residences[owner.id].invocations
    assert info.cwd == str(invocation.cwd)
    assert invocation.home is not None
    assert info.config == str(invocation.home / ".claude")
    assert "--safe-mode" not in info.argv
    settings = json.loads(info.argv[info.argv.index("--settings") + 1])
    assert settings == {
        "autoMemoryDirectory": memory_dir,
        "autoMemoryEnabled": True,
        "sandbox": {"enabled": False},
    }
    environments = invocation.workspace.storage.environments
    assert environments is not None
    assert f"--add-dir={invocation.habitat.path(environments)}" in info.argv
    assert "--strict-mcp-config" not in info.argv
    assert "--setting-sources=user,project,local" in info.argv
    with pytest.raises(ProcessLookupError):
        os.kill(info.pid, 0)
