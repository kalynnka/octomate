"""Run the complete ZCode ACP process inside a scoped SRT habitat."""

import asyncio
import json
import os
import signal
import sys
from contextlib import AsyncExitStack, suppress
from pathlib import Path

import acp
import pytest
from acp import schema
from acp.utils import request_model
from octomate_protocol.acp import RUN_METADATA_KEY, AcpRunMetadata
from pydantic import SecretStr
from pydantic_ai import AgentRunResultEvent, BinaryContent
from pydantic_ai.messages import FunctionToolResultEvent
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import OctomateConfig, ZcodeConfig
from octomate.database import async_session
from octomate.events import HabitatProgressEvent
from octomate.habitat.srt import SrtHabitat
from octomate.managers.habitat import Invocation
from octomate.nerve import HabitatTopic
from octomate.schemas.messages import ModelResponse
from octomate.schemas.runs import AgentRun
from octomate.schemas.thread import ThreadKey, ThreadMessage
from octomate.tentacles.acp.client import AcpProvider, NativeAcpClient
from octomate.tentacles.acp.workspace import workspace
from octomate.tentacles.zcode import ZcodeTentacle
from tests.agent.zcode.test_tentacle import zcode_config as zcode_config
from tests.cli.zcode.test_adapter import Client
from tests.cli.zcode.test_adapter import initialize as initialize
from tests.cli.zcode.test_adapter import provider as provider
from tests.support.invocations import invocation_for
from tests.support.managers import a_project, a_registry
from tests.support.users import a_user, auth_config

REPO = Path(__file__).resolve().parents[3]


async def test_adapter_process_cannot_read_sibling_and_keeps_session_state(
    habitat: SrtHabitat,
    provider: AcpProvider,
    initialize: schema.InitializeRequest,
    tmp_path: Path,
) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    config = tmp_path / "session-state"
    config.mkdir()
    forbidden = tmp_path / "another-volume"
    forbidden.write_text("PRIVATE_SIBLING_CANARY")
    habitat.config.read_paths.extend(
        [
            REPO / "cli",
            REPO / "protocol",
            REPO / "tests/cli/zcode/fixtures",
            Path(sys.base_prefix).parent,
        ]
    )
    provider.execution = "habitat"
    provider.env["ZCODE_TEST_ROOT"] = SecretStr(str(config))
    provider.env["ZCODE_TEST_FORBIDDEN"] = SecretStr(str(forbidden))
    callbacks = Client()
    async with (
        asyncio.timeout(30),
        workspace(habitat, str(tree), state_paths=(config,)) as scoped,
    ):
        assert scoped is not None
        async with NativeAcpClient.connect(
            provider,
            callbacks.handle,
            initialize,
            habitat=scoped.habitat,
            cwd=str(tree),
        ) as client:
            session = await client.new_session(
                schema.NewSessionRequest(cwd=str(tree), mcp_servers=[])
            )
            result = await request_model(
                client.connection,
                "session/prompt",
                schema.PromptRequest(
                    session_id=session.session_id, prompt=[acp.text_block("isolation")]
                ),
                schema.PromptResponse,
            )
            assert result.stop_reason == "end_turn"
    async with workspace(habitat, str(tree), state_paths=(config,)) as scoped:
        assert scoped is not None
        async with NativeAcpClient.connect(
            provider,
            callbacks.handle,
            initialize,
            habitat=scoped.habitat,
            cwd=str(tree),
        ) as client:
            await request_model(
                client.connection,
                "session/resume",
                schema.ResumeSessionRequest(
                    session_id=session.session_id, cwd=str(tree), mcp_servers=[]
                ),
                schema.ResumeSessionResponse,
            )
    assert (config / "isolation-proof").read_text() == "denied"
    assert not habitat.processes


async def test_registered_zcode_runs_entire_provider_inside_srt(
    habitat: SrtHabitat,
    zcode_config: ZcodeConfig,
    tmp_path: Path,
    in_memory_engine: AsyncEngine,
) -> None:
    habitat.config.read_paths.extend(
        [
            REPO / "cli",
            REPO / "protocol",
            REPO / "tests/cli/zcode/fixtures",
            Path(sys.base_prefix).parent,
        ]
    )
    app = Octomate(
        config=OctomateConfig.model_validate(
            {
                "auth": auth_config(),
                "habitats": {"confined": habitat.config},
                "tentacles": {"zcode": zcode_config},
            }
        )
    )
    app.volumes.host_storage.root = tmp_path / "volumes"
    agent = app.connect(
        ZcodeTentacle(
            "zcode",
            app,
            config=zcode_config,
            auth=app.auth,
            habitats=app.habitats["confined"],
        )
    )
    user = await a_user("zcode-owner")
    sender = await app.users.native_profile(agent.id, user.username)
    assert sender is not None
    sender = await app.users.ensure_profile(agent.id, sender)
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id=agent.id,
            chat_type="thread",
            chat_id=str(user.id),
            channel_thread_id=uuid7().hex,
        )
    )
    forbidden = tmp_path / "another-user"
    forbidden.write_text("PRIVATE_SIBLING_CANARY")
    agent.config.provider.env["ZCODE_TEST_FORBIDDEN"] = SecretStr(str(forbidden))
    try:
        async with agent:
            assert agent.info.default_model == "personal/model"
            async with invocation_for(
                agent,
                conversation_address=thread.key.address(sender.channel_user_id),
                thread_id=thread.id,
                owner_id=sender.user_id,
            ) as invocation:
                assert "config" in invocation.workspace.volumes
                storage = invocation.habitat.path(
                    invocation.workspace.volumes["config"]
                )
                agent.config.provider.env["ZCODE_TEST_USER_STORAGE"] = SecretStr("1")
                result = await agent.run(
                    "isolation",
                    invocation=invocation,
                    conversation_address=thread.key.address(sender.channel_user_id),
                    interactive=False,
                )
                assert result.output == "answer"
                assert (
                    Path(storage) / ".zcode/isolation-proof"
                ).read_text() == "denied"
    finally:
        await app.habitats["confined"].close()


async def test_users_keep_separate_state_and_resume_after_agent_restart(
    habitat: SrtHabitat,
    zcode_config: ZcodeConfig,
    tmp_path: Path,
    in_memory_engine: AsyncEngine,
) -> None:
    habitat.config.read_paths.extend(
        [
            REPO / "cli",
            REPO / "protocol",
            REPO / "tests/cli/zcode/fixtures",
            Path(sys.base_prefix).parent,
        ]
    )
    app = Octomate(
        config=OctomateConfig.model_validate(
            {
                "auth": auth_config(),
                "habitats": {"confined": habitat.config},
                "tentacles": {"zcode": zcode_config},
            }
        )
    )
    app.volumes.host_storage.root = tmp_path / "volumes"
    agent = app.connect(
        ZcodeTentacle(
            "zcode",
            app,
            config=zcode_config,
            auth=app.auth,
            habitats=app.habitats["confined"],
        )
    )
    forbidden = tmp_path / "private-canary"
    forbidden.write_text("private")
    invocations: list[Invocation] = []
    roots: list[Path] = []

    async def run_owned(index: int, agent: ZcodeTentacle, turn: int) -> str:
        invocation = invocations[index]
        thread = await app.threads.get(invocation.thread_id, with_messages=False)
        assert thread is not None
        profile = await app.users.native_profile(
            agent.id, "alice" if index == 0 else "bob"
        )
        assert profile is not None
        environment = agent.runtime_environment(invocation)
        assert environment["ZCODE_CREDENTIALS_FILE"] == str(
            roots[index] / "v2/credentials.json"
        )
        assert environment["ZCODE_CREDENTIAL_SECRET"] == ""
        assert environment["ZCODE_CREDENTIAL_SECRET_FILE"] == str(
            roots[index] / "credential-secret"
        )
        if turn == 0:
            await agent.conversations.set_permission_mode(
                invocation.conversation,
                "guarded" if index == 0 else "build",
            )
            await agent.conversations.set_effort(invocation.conversation, "high")
        result = await agent.run(
            "isolation",
            invocation=invocation,
            conversation_address=thread.key.address(profile.channel_user_id),
            model=("personal/other" if index == 0 else "personal/model")
            if turn == 0
            else None,
            interactive=False,
        )
        assert isinstance(result.output, str)
        return result.output

    async with AsyncExitStack() as resources:
        resources.push_async_callback(app.habitats["confined"].close)
        for name in ("alice", "bob"):
            user = await a_user(name)
            profile = await app.users.native_profile(agent.id, user.username)
            assert profile is not None
            profile = await app.users.ensure_profile(agent.id, profile)
            thread = await app.threads.ensure(
                ThreadKey(
                    channel_tentacle_id=agent.id,
                    chat_type="thread",
                    chat_id=str(user.id),
                    channel_thread_id=uuid7().hex,
                )
            )
            invocation = await resources.enter_async_context(
                invocation_for(
                    agent,
                    conversation_address=thread.key.address(profile.channel_user_id),
                    thread_id=thread.id,
                    owner_id=user.id,
                )
            )
            invocations.append(invocation)
            assert "config" in invocation.workspace.volumes
            root = (
                Path(invocation.habitat.path(invocation.workspace.volumes["config"]))
                / ".zcode"
            )
            roots.append(root)
            (root / "v2").mkdir(parents=True, exist_ok=True)
            (root / "v2/credentials.json").write_text(name)
        for turn in range(2):
            async with agent:
                agent.config.provider.env.update(
                    {
                        "ZCODE_TEST_USER_STORAGE": SecretStr("1"),
                        "ZCODE_TEST_FORBIDDEN": SecretStr(str(forbidden)),
                        "ZCODE_TEST_PEERS": SecretStr(
                            json.dumps(
                                [str(root / "v2/credentials.json") for root in roots]
                            )
                        ),
                        "ZCODE_CREDENTIALS_FILE": SecretStr(
                            "/forbidden/credentials.json"
                        ),
                        "ZCODE_CREDENTIAL_SECRET": SecretStr(
                            "operator-secret-must-not-be-used"
                        ),
                    }
                )

                assert await asyncio.gather(
                    run_owned(0, agent, turn), run_owned(1, agent, turn)
                ) == [
                    "answer",
                    "answer",
                ]
            agent = ZcodeTentacle(
                "zcode",
                app,
                config=zcode_config,
                auth=app.auth,
                habitats=app.habitats["confined"],
            )
        sessions: list[str] = []
        for index, root in enumerate(roots):
            messages = [
                json.loads(line)
                for line in (root / "requests.jsonl").read_text().splitlines()
            ]
            creates = [
                message
                for message in messages
                if message.get("method") == "session/create"
            ]
            resumes = [
                message
                for message in messages
                if message.get("method") == "session/resume"
            ]
            assert len(creates) == len(resumes) == 1
            session_id = creates[0]["params"]["sessionId"]
            assert resumes[0]["params"]["sessionId"] == session_id
            sessions.append(session_id)
            snapshot = json.loads((root / session_id).read_text())
            assert snapshot["settings"]["model"]["current"]["modelId"] == (
                "other" if index == 0 else "model"
            )
            assert snapshot["settings"]["mode"]["current"] == (
                "guarded" if index == 0 else "build"
            )
            assert snapshot["settings"]["thoughtLevel"]["current"] == "high"
            assert (root / "v2/credentials.json").read_text() == (
                "alice" if index == 0 else "bob"
            )
            assert (
                len(
                    [
                        message
                        for message in messages
                        if message.get("method") == "session/close"
                    ]
                )
                == 2
            )
        assert sessions[0] != sessions[1]

        await agent.conversations.set_external_id(
            invocations[1].conversation, sessions[0]
        )
        async with agent:
            agent.config.provider.env["ZCODE_TEST_USER_STORAGE"] = SecretStr("1")
            with pytest.raises(acp.RequestError):
                await run_owned(1, agent, 2)
        messages = [
            json.loads(line)
            for line in (roots[1] / "requests.jsonl").read_text().splitlines()
        ]
        assert (
            len(
                [
                    message
                    for message in messages
                    if message.get("method") == "session/create"
                ]
            )
            == 1
        )
        assert (roots[0] / "v2/credentials.json").read_text() == "alice"


async def test_project_worktree_survives_idle_shutdown_and_reaps_provider_child(
    habitat: SrtHabitat,
    zcode_config: ZcodeConfig,
    tmp_path: Path,
    in_memory_engine: AsyncEngine,
) -> None:
    habitat.config.read_paths.extend(
        [
            REPO / "cli",
            REPO / "protocol",
            REPO / "tests/cli/zcode/fixtures",
            Path(sys.base_prefix).parent,
        ]
    )
    app = Octomate(
        config=OctomateConfig.model_validate(
            {
                "auth": auth_config(),
                "habitats": {
                    "confined": habitat.config.model_copy(update={"idle_timeout": 0.01})
                },
            }
        )
    )
    app.volumes.host_storage.root = tmp_path / "volumes"
    user = await a_user("project-owner")
    source = tmp_path / "source"
    source.mkdir()
    (source / "README.md").write_text("project source")
    project = a_project(source, name="work", owner_id=user.id)
    app.workspaces.projects = await a_registry(project)
    agent = app.connect(
        ZcodeTentacle(
            "zcode",
            app,
            config=zcode_config,
            auth=app.auth,
            habitats=app.habitats["confined"],
        )
    )
    profile = await app.users.native_profile(agent.id, user.username)
    assert profile is not None
    profile = await app.users.ensure_profile(agent.id, profile)
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id=agent.id,
            chat_type="thread",
            chat_id=str(user.id),
            channel_thread_id=uuid7().hex,
        ),
        project=project,
    )
    address = thread.key.address(profile.channel_user_id)
    children: list[int] = []
    paths: list[Path] = []
    sessions: list[str | None] = []
    manager = app.habitats["confined"]

    async def run_project() -> None:
        async with manager.nerve.subscribe(HabitatTopic(user.id)) as events:
            async with invocation_for(
                agent,
                conversation_address=address,
                thread_id=thread.id,
                owner_id=user.id,
            ) as invocation:
                assert invocation.workspace.project is not None
                assert invocation.workspace.project.id == project.id
                paths.append(invocation.workspace.path)
                await agent.run(
                    "background",
                    invocation=invocation,
                    conversation_address=address,
                    interactive=False,
                )
                conversation = await app.conversations.get(
                    invocation.conversation.id, with_runs=False
                )
                sessions.append(conversation.external_id)
                assert "config" in invocation.workspace.volumes
                config = Path(
                    invocation.habitat.path(invocation.workspace.volumes["config"])
                )
                children.append(int((config / ".zcode/child.pid").read_text()))
                assert (
                    invocation.workspace.path / "agent-work.txt"
                ).read_text() == "work survives release"
            residence = manager.residences[user.id]
            assert not residence.invocations
            async with asyncio.timeout(10):
                event = (await events.receive()).event
                while not (
                    isinstance(event, HabitatProgressEvent) and event.phase == "stopped"
                ):
                    event = (await events.receive()).event
            assert isinstance(residence.habitat, SrtHabitat)
            assert not residence.habitat.processes
            with pytest.raises(ProcessLookupError):
                os.kill(children[-1], 0)

    try:
        async with agent:
            agent.config.provider.env["ZCODE_TEST_USER_STORAGE"] = SecretStr("1")
            for _ in range(2):
                await run_project()
        assert paths[0] == paths[1]
        assert sessions[0] is not None
        assert sessions[0] == sessions[1]
        assert not (source / "agent-work.txt").exists()
    finally:
        await manager.close()
        for pid in children:
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


@pytest.mark.parametrize(
    "prompt", ["rich", "private-error", "bad-usage", "closed-stream", "rich-max"]
)
async def test_driven_content_and_records_agree_inside_srt(
    habitat: SrtHabitat,
    zcode_config: ZcodeConfig,
    tmp_path: Path,
    in_memory_engine: AsyncEngine,
    prompt: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    habitat.config.read_paths.extend(
        [
            REPO / "cli",
            REPO / "protocol",
            REPO / "tests/cli/zcode/fixtures",
            Path(sys.base_prefix).parent,
        ]
    )
    app = Octomate(
        config=OctomateConfig.model_validate(
            {"auth": auth_config(), "habitats": {"confined": habitat.config}}
        )
    )
    app.volumes.host_storage.root = tmp_path / "volumes"
    agent = app.connect(
        ZcodeTentacle(
            "zcode",
            app,
            config=zcode_config,
            auth=app.auth,
            habitats=app.habitats["confined"],
        )
    )
    user = await a_user("record-owner")
    profile = await app.users.native_profile(agent.id, user.username)
    assert profile is not None
    profile = await app.users.ensure_profile(agent.id, profile)
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id=agent.id,
            chat_type="thread",
            chat_id=str(user.id),
            channel_thread_id=uuid7().hex,
        )
    )
    address = thread.key.address(profile.channel_user_id)
    heard = []
    async with AsyncExitStack() as resources:
        resources.push_async_callback(app.habitats["confined"].close)
        await resources.enter_async_context(agent)
        invocation = await resources.enter_async_context(
            invocation_for(
                agent,
                conversation_address=address,
                thread_id=thread.id,
                owner_id=user.id,
            )
        )
        await agent.conversations.set_permission_mode(
            invocation.conversation, "guarded"
        )
        agent.config.provider.env["ZCODE_TEST_USER_STORAGE"] = SecretStr("1")
        events = agent.run_stream_events(
            [prompt, BinaryContent(data=b"image", media_type="image/png")],
            invocation=invocation,
            conversation_address=address,
            interactive=False,
            model="personal/other",
            effort="high",
        )
        stream = await resources.enter_async_context(events)
        failure: acp.RequestError | None = None
        try:
            async for event in stream:
                heard.append(event)
        except acp.RequestError as error:
            failure = error
    assert (failure is None) == (prompt == "rich")
    assert sum(isinstance(event, FunctionToolResultEvent) for event in heard) == 1
    async with async_session() as session:
        [run] = await session.list(AgentRun)
        await run.messages
        response = run.messages[-1]
        assert isinstance(response, ModelResponse)
        assert run.model_name == "personal/other"
        assert run.permission_mode == "guarded"
        assert run.native_turn_id is not None
        assert response.metadata is not None
        info = AcpRunMetadata.model_validate(response.metadata[RUN_METADATA_KEY])
        assert info.effort == "high"
        assert info.trace_id == "fixture-trace"
        assert info.phase == ("completed" if prompt == "rich" else "failed")
        if prompt == "rich":
            result = heard[-1]
            assert isinstance(result, AgentRunResultEvent)
            assert result.result.output == "commentary\n\nanswer"
            assert (
                result.result.usage.input_tokens == response.usage.input_tokens == 100
            )
            assert result.result.usage.requests == 2
            assert run.started_at is not None
            assert response.timestamp is not None
            assert run.started_at < response.timestamp
        else:
            messages = await session.list(ThreadMessage)
            assert any("commentary" in str(message.segments) for message in messages)
            assert "fixture-trace" in caplog.text
    assert "private-fixture-secret" not in caplog.text
