"""Outbound ACP runs use ordinary threads, reflex dispatch, and deferred actions."""

import asyncio
import json
import sys
from collections.abc import AsyncGenerator
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID

import acp
import pytest
from anyio import Path as AsyncPath
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from pydantic_ai import BinaryContent
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import AcpAgentConfig, OctomateConfig
from octomate.config.agents.common import AgentHabitatConfig
from octomate.database import async_session
from octomate.events import (
    ActionBatchEvent,
    ReflexAsleepEvent,
    RunEndedEvent,
    RunErrorEvent,
    RunReadyEvent,
    RunResultEvent,
    RunStartedEvent,
    TodoSnapshotEvent,
)
from octomate.mcp.gateway import CONVERSATION_HEADER
from octomate.nerve import ThreadTopic
from octomate.schemas.auth import RuntimeApiKey
from octomate.schemas.conversation import Conversation
from octomate.schemas.deferred import DeferredActionBatch
from octomate.schemas.events import MessageEvent
from octomate.schemas.messages import ModelResponse
from octomate.schemas.runs import AgentRun
from octomate.schemas.segments import TextSegment
from octomate.schemas.thread import MessageBinding, Thread, ThreadKey, ThreadMessage
from octomate.schemas.user import UserProfile
from octomate.signals import (
    AsleepSignal,
    DeferredActionBatchResponse,
    DrivenAwakeSignal,
)
from octomate.tentacles.acp.base import AcpAgentTentacle
from octomate.tentacles.acp.channel import AcpChannelTentacle
from octomate.tentacles.acp.client import AcpProvider
from octomate.tentacles.agent import NativeTrait
from tests.agent.acp.test_client import adapter_environment as adapter_environment
from tests.agent.acp.test_routes import initialize, new_session, rpc
from tests.habitat.test_contracts import IMAGE
from tests.support.invocations import invocation_for
from tests.support.managers import a_project, a_registry
from tests.support.nerve import listening, publish_signal, settled
from tests.support.users import a_user, auth_config


@pytest.fixture
def custom_provider(tmp_path: Path) -> AcpProvider:
    return AcpProvider.model_validate(
        {
            "command": sys.executable,
            "args": [str(Path(__file__).with_name("fixtures") / "acp_agent.py")],
            "env": {
                "ACP_TEST_LOG": str(tmp_path / "custom-requests.jsonl"),
                "ACP_TEST_MODELS": "grouped",
                "ACP_TEST_TEXT": "custom harness answer",
            },
        }
    )


def test_acp_profile_uses_the_selected_variable_for_any_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = AcpProvider(command="/opt/bin/runner", args=["my-agent", "--acp"])
    config = AcpAgentConfig(
        provider=provider, host_provider=True, host_profile_env="MY_AGENT_DIR"
    )
    monkeypatch.delenv("MY_AGENT_DIR", raising=False)
    assert config.profile_path is None
    monkeypatch.setenv("MY_AGENT_DIR", str(tmp_path / "custom"))
    assert config.profile_path == tmp_path / "custom"
    other = AcpAgentConfig(
        provider=provider,
        host_provider=True,
        host_profile_env="MY_AGENT_DIR",
        host_profile=tmp_path / "other",
    )
    assert other.profile_path == tmp_path / "other"
    assert config.profile_path == tmp_path / "custom"
    with pytest.raises(ValidationError, match="host_profile_env"):
        AcpAgentConfig(provider=provider, host_profile_env="invalid name")


@pytest.mark.parametrize("variable", ["HOME", "MY_AGENT_DIR"])
def test_acp_host_profile_cannot_be_set_in_the_shared_environment(
    variable: str,
) -> None:
    provider = AcpProvider(command="runner", env={variable: SecretStr("/shared")})
    with pytest.raises(ValidationError, match="use host_profile"):
        AcpAgentConfig(provider=provider, host_provider=True, host_profile_env=variable)
    assert (
        AcpAgentConfig(provider=provider, host_profile_env=variable).profile_path
        is None
    )


@pytest.mark.parametrize("supports_close", [False, True])
@pytest.mark.parametrize(
    "habitat",
    [{"type": "native"}, {"type": "sbx", "image": IMAGE}],
    ids=["native", "sbx"],
)
async def test_catalog_discovery_closes_its_temporary_session_when_supported(
    custom_provider: AcpProvider,
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
    supports_close: bool,
    habitat: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider = AcpProvider.model_validate(
        {
            **custom_provider.model_dump(),
            "env": {
                **custom_provider.env,
                "ACP_TEST_CLOSE": "1" if supports_close else "0",
            },
        }
    )
    host = Octomate(
        config=OctomateConfig.model_validate({"habitats": {"selected": habitat}})
    )
    agent = AcpAgentTentacle(
        "custom",
        host,
        config=AcpAgentConfig(
            provider=provider, habitat=AgentHabitatConfig(name="selected")
        ),
        deps=host.managers,
    )
    host.connect(agent)
    async with agent:
        assert "ACP cannot verify delegation" not in caplog.text
        assert set(agent.catalog.models) == {"fast", "careful"}
        assert host.invocations.options(agent).get("agent_provider") == "scripted"
        messages = [
            json.loads(line)["message"]
            for line in (tmp_path / "custom-requests.jsonl").read_text().splitlines()
        ]
        closing = [one for one in messages if one["method"] == "session/close"]
        assert len(closing) == int(supports_close)
        if supports_close:
            assert messages[-1] == closing[0]
            assert closing[0]["params"] == {"sessionId": "native-1"}


@pytest.mark.parametrize(
    ("field", "reopen", "protocol", "kind"),
    [
        ("id", "resume", "openai-responses", "openai"),
        ("providerId", "load", "openai-chat", "openai-chat"),
        ("id", "load", "anthropic", "anthropic"),
    ],
)
async def test_native_acp_reopens_the_same_session_with_the_current_provider(
    custom_provider: AcpProvider,
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
    field: str,
    reopen: str,
    protocol: str,
    kind: str,
) -> None:
    slot = {field: "primary", "supported": [protocol], "required": True}
    custom_provider.env["ACP_TEST_PROVIDERS"] = SecretStr(json.dumps([slot]))
    custom_provider.env["ACP_TEST_LOAD"] = SecretStr("1" if reopen == "load" else "0")
    app = Octomate(
        config=OctomateConfig.model_validate(
            {
                "auth": auth_config(),
                "habitats": {
                    "native": {"type": "native"},
                    "sbx": {"type": "sbx", "image": "test@sha256:" + "a" * 64},
                },
                "providers": [
                    {
                        "name": "one",
                        "type": kind,
                        "api_key": "key-one",
                        "base_url": "https://one.invalid/v1",
                        "models": {"careful": {}},
                    },
                    {
                        "name": "two",
                        "type": kind,
                        "api_key": "key-two",
                        "base_url": "https://two.invalid/v1",
                    },
                    {"name": "unknown", "type": "gemini", "api_key": "unused"},
                    {"name": "missing", "type": kind},
                ],
            }
        )
    )
    agent = app.connect(
        AcpAgentTentacle(
            "custom",
            app,
            config=AcpAgentConfig(provider=custom_provider),
            deps=app.managers,
        )
    )
    (catalog,) = app.invocations.options(agent)["catalogs"]
    assert all(choice.provider is None for choice in catalog["choices"])

    async def run(thread: Thread, sender: UserProfile) -> None:
        address = thread.key.address(sender.channel_user_id)
        async with invocation_for(
            agent,
            conversation_address=address,
            thread_id=thread.id,
            owner_id=sender.user_id,
        ) as invocation:
            await agent.run(
                "hello",
                conversation_address=address,
                invocation=invocation,
                interactive=False,
            )

    async with agent:
        discovered, configured = app.invocations.options(agent)["catalogs"]
        assert {(c.provider, c.habitat.mode) for c in discovered["choices"]} == {
            (None, "native"),
            (None, "hosted"),
            ("two", "native"),
            ("two", "hosted"),
        }
        assert [route.model for route in configured["routes"]] == ["one:careful"]
        assert {(c.provider, c.habitat.mode) for c in configured["choices"]} == {
            ("one", "native"),
            ("one", "hosted"),
        }
        for name in ("one", "two"):
            user = await a_user(name)
            sender = await app.users.link_verified_profile(agent.id, name, user)
            thread = await app.threads.ensure(
                ThreadKey(
                    channel_tentacle_id=agent.id,
                    chat_type="thread",
                    chat_id=str(user.id),
                    channel_thread_id=uuid7().hex,
                ),
                owner_id=user.id,
            )
            session_id = None
            for method, selected in [
                ("new", name),
                (reopen, "two" if name == "one" else "one"),
            ]:
                await app.users.update_preferences(
                    user.id, {"agents": {agent.id: {"provider": selected}}}
                )
                await run(thread, sender)
                requests = [
                    json.loads(line)["message"]
                    for line in (tmp_path / "custom-requests.jsonl")
                    .read_text()
                    .splitlines()
                ]
                assert [item["method"] for item in requests[:4]] == [
                    "initialize",
                    "providers/list",
                    "providers/set",
                    f"session/{method}",
                ]
                assert [
                    item["params"]["value"]
                    for item in requests
                    if item.get("method") == "session/set_config_option"
                    and item["params"]["configId"] == "engine"
                ] == (["careful"] if selected == "one" else [])
                assert requests[2]["params"] == {
                    field: "primary",
                    "apiType": protocol,
                    "baseUrl": f"https://{selected}.invalid/v1",
                    "headers": {"x-api-key": f"key-{selected}"}
                    if kind == "anthropic"
                    else {"Authorization": f"Bearer key-{selected}"},
                }
                prompt = next(
                    item for item in requests if item["method"] == "session/prompt"
                )
                if method == "new":
                    session_id = prompt["params"]["sessionId"]
                else:
                    assert requests[3]["params"]["sessionId"] == session_id
                    assert prompt["params"]["sessionId"] == session_id

        secondary = {**slot, field: "secondary"}
        for offered in ([slot, secondary], [secondary]):
            custom_provider.env["ACP_TEST_PROVIDERS"] = SecretStr(json.dumps(offered))
            with pytest.raises(ValueError, match="no longer offers"):
                await run(thread, sender)
            requests = (tmp_path / "custom-requests.jsonl").read_text().splitlines()
            assert [json.loads(line)["message"]["method"] for line in requests] == [
                "initialize",
                "providers/list",
            ]
        custom_provider.env.pop("ACP_TEST_PROVIDERS")
        with pytest.raises(ValueError, match="no longer offers"):
            await run(thread, sender)
        requests = (tmp_path / "custom-requests.jsonl").read_text().splitlines()
        assert [json.loads(line)["message"]["method"] for line in requests] == [
            "initialize"
        ]
        app.config.providers.root.pop(0)
        with pytest.raises(ValueError, match="Unknown provider 'one'"):
            await run(thread, sender)
        await app.users.update_preferences(user.id, {})
        await run(thread, sender)
        requests = (tmp_path / "custom-requests.jsonl").read_text().splitlines()
        assert [json.loads(line)["message"]["method"] for line in requests[:2]] == [
            "initialize",
            f"session/{reopen}",
        ]
        assert json.loads(requests[1])["message"]["params"]["sessionId"] == session_id


async def test_acp_requires_unambiguous_format_and_slot(
    custom_provider: AcpProvider,
) -> None:
    primary = {"id": "primary", "supported": ["openai-chat"], "required": True}
    secondary = {**primary, "id": "secondary"}
    unknown = {"id": "other", "supported": ["openai", "_custom"], "required": False}
    app = Octomate(
        config=OctomateConfig.model_validate(
            {
                "auth": auth_config(),
                "habitats": {"native": {"type": "native"}},
                "providers": [
                    {"name": "responses", "type": "openai", "api_key": "unused"},
                    {"name": "chat", "type": "openai-chat", "api_key": "unused"},
                    {"name": "deepseek", "type": "deepseek", "api_key": "unused"},
                ],
            }
        )
    )
    agent = app.connect(
        AcpAgentTentacle(
            "custom",
            app,
            config=AcpAgentConfig(provider=custom_provider),
            deps=app.managers,
        )
    )
    saved = app.invocations.options(agent)["default"].copy()
    saved["provider"] = "chat"
    custom_provider.env["ACP_TEST_PROVIDERS"] = SecretStr(json.dumps([unknown]))
    async with agent:
        with pytest.raises(
            ValueError, match=r"does not support openai-chat.*Update or clear"
        ):
            app.invocations.validate(agent, saved)
    custom_provider.env["ACP_TEST_PROVIDERS"] = SecretStr(
        json.dumps([primary, secondary])
    )
    async with agent:
        with pytest.raises(ValueError, match=r"multiple routes.*Update or clear"):
            app.invocations.validate(agent, saved)
        (catalog,) = app.invocations.options(agent)["catalogs"]
        assert all(choice.provider is None for choice in catalog["choices"])
    custom_provider.env["ACP_TEST_PROVIDERS"] = SecretStr(
        json.dumps([unknown, secondary])
    )
    async with agent:
        habitat, _ = app.invocations.validate(agent, saved)
        assert habitat is app.habitats.pool("native")
        (catalog,) = app.invocations.options(agent)["catalogs"]
        assert {choice.provider for choice in catalog["choices"]} == {
            None,
            "chat",
            "deepseek",
        }
        other = app.connect(
            AcpAgentTentacle("other", app, config=agent.config, deps=app.managers)
        )
        assert other.config is agent.config
        with pytest.raises(ValueError, match="does not support openai-chat"):
            app.invocations.validate(other, saved)


@pytest.mark.parametrize("catalog", ["grouped", "flat", "none"])
@pytest.mark.parametrize(
    ("reopen", "supports_directories"),
    [("load", True), ("resume", True), ("resume", False)],
)
@pytest.mark.parametrize("with_image", [False, True])
async def test_custom_harness_discovers_selects_and_reopens(
    custom_provider: AcpProvider,
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
    catalog: str,
    reopen: str,
    supports_directories: bool,
    with_image: bool,
) -> None:
    provider = AcpProvider.model_validate(
        {
            **custom_provider.model_dump(),
            "env": {
                **custom_provider.env,
                "ACP_TEST_MODELS": "" if catalog == "none" else catalog,
                "ACP_TEST_USAGE": "1",
                "ACP_TEST_LOAD": "1" if reopen == "load" else "0",
                "ACP_TEST_DIRECTORIES": "1" if supports_directories else "0",
            },
        }
    )
    app = Octomate(config=OctomateConfig(auth=auth_config()))
    agent = app.connect(
        AcpAgentTentacle(
            "custom",
            app,
            config=AcpAgentConfig(provider=provider),
            deps=app.managers,
        )
    )
    user = await a_user("alice")
    sender = await app.users.link_verified_profile(agent.id, user.username, user)
    projects = [
        a_project(tmp_path / name, owner_id=user.id)
        for name in ("primary", "additional")
    ]
    for project in projects:
        project.root.mkdir()
    app.workspaces.projects = await a_registry(*projects)
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id=agent.id,
            chat_type="thread",
            chat_id=str(user.id),
            channel_thread_id=uuid7().hex,
        ),
        project=projects[0],
        additional_projects=projects[1:] if supports_directories else [],
        owner_id=user.id,
    )
    async with agent:
        assert set(agent.catalog.models) == (
            {"default"} if catalog == "none" else {"fast", "careful"}
        )
        assert agent.catalog.default_model == (None if catalog == "none" else "fast")
        assert agent.catalog is agent.deps.providers.models(agent.id)
        assert not isinstance(agent, NativeTrait)
        assert agent.routers() == ()
        async with async_session() as session:
            assert not await session.list(Conversation)
            assert not await session.list(AgentRun)
        for model in ["default", None] if catalog == "none" else ["careful", "fast"]:
            async with invocation_for(
                agent,
                conversation_address=thread.key.address(sender.channel_user_id),
                thread_id=thread.id,
                owner_id=sender.user_id,
                model=model,
            ) as invocation:
                result = await agent.run(
                    ["hello", BinaryContent(data=b"image", media_type="image/png")]
                    if with_image
                    else "hello",
                    conversation_address=thread.key.address(sender.channel_user_id),
                    invocation=invocation,
                    interactive=False,
                )
            assert result.output == "custom harness answer"
            requests = [
                json.loads(line)["message"]
                for line in (tmp_path / "custom-requests.jsonl")
                .read_text()
                .splitlines()
            ]
            prompt_request = next(
                item
                for item in reversed(requests)
                if item.get("method") == "session/prompt"
            )
            images = [
                part
                for part in prompt_request["params"]["prompt"]
                if part["type"] == "image"
            ]
            assert images == (
                [{"type": "image", "data": "aW1hZ2U=", "mimeType": "image/png"}]
                if with_image
                else []
            )
            session_request = next(
                item
                for item in requests
                if item["method"] in {"session/new", "session/load", "session/resume"}
            )
            assert session_request["params"]["cwd"] == str(invocation.cwd)
            if supports_directories:
                assert session_request["params"]["additionalDirectories"] == list(
                    map(str, invocation.writable_dirs)
                )
            else:
                assert invocation.writable_dirs
                assert "additionalDirectories" not in session_request["params"]
            assert "replayed history" not in result.output
        with pytest.raises(ValueError, match="does not serve model"):
            agent.catalog.select(agent.id, "unknown")
    async with async_session() as session:
        [conversation] = await session.list(Conversation)
        runs = await session.list(AgentRun)
        assert len(runs) == 2
        assert {run.conversation_id for run in runs} == {conversation.id}
        assert [run.model_name for run in runs] == (
            [None, None] if catalog == "none" else ["careful", "fast"]
        )
        assert conversation.agent_tentacle_id == agent.id
        for run in runs:
            assert run.context_used == 32000
            assert run.context_window == 128000
            await run.messages
            response = run.messages[-1]
            assert isinstance(response, ModelResponse)
            assert response.usage.input_tokens == 0
            assert response.metadata is not None
            assert response.metadata["usage"] == {
                "inputTokens": 9999,
                "outputTokens": 1,
                "totalTokens": 10000,
            }
        [key] = await session.list(RuntimeApiKey)
        assert key.revoked_at is None
        assert key.scopes == ["mcp"]
    messages = [
        json.loads(line)["message"]
        for line in (tmp_path / "custom-requests.jsonl").read_text().splitlines()
    ]
    assert messages[1]["method"] == f"session/{reopen}"
    assert not agent.routes(agent.catalog)


@pytest.mark.parametrize("lifecycle", ["new", "load", "resume"])
async def test_required_roots_rejected_before_provider_session_request(
    custom_provider: AcpProvider,
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
    lifecycle: str,
) -> None:
    provider = AcpProvider.model_validate(
        {
            **custom_provider.model_dump(),
            "env": {
                **custom_provider.env,
                "ACP_TEST_DIRECTORIES": "0",
                "ACP_TEST_LOAD": "0" if lifecycle == "resume" else "1",
            },
        }
    )
    app = Octomate(config=OctomateConfig(auth=auth_config()))
    agent = app.connect(
        AcpAgentTentacle(
            "custom",
            app,
            config=AcpAgentConfig(provider=provider),
            deps=app.managers,
        )
    )
    user = await a_user("alice")
    sender = await app.users.link_verified_profile(agent.id, user.username, user)
    projects = [
        a_project(tmp_path / name, owner_id=user.id)
        for name in ("primary", "additional")
    ]
    for project in projects:
        project.root.mkdir()
    app.workspaces.projects = await a_registry(*projects)
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id=agent.id,
            chat_type="thread",
            chat_id=str(user.id),
            channel_thread_id=uuid7().hex,
        ),
        project=projects[0],
        additional_projects=projects[1:],
        owner_id=user.id,
    )
    async with agent:
        external_id = None if lifecycle == "new" else "existing-session"
        if external_id is not None:
            conversation = await agent.resolve_conversation(
                thread.id,
                conversation_address=thread.key.address(sender.channel_user_id),
            )
            await agent.deps.conversations.set_external_id(conversation, external_id)
        async with invocation_for(
            agent,
            conversation_address=thread.key.address(sender.channel_user_id),
            thread_id=thread.id,
            owner_id=user.id,
        ) as invocation:
            assert invocation.conversation.external_id == external_id
            with pytest.raises(ValueError, match="additional workspace directories"):
                await agent.run(
                    "hello",
                    conversation_address=thread.key.address(sender.channel_user_id),
                    invocation=invocation,
                    interactive=False,
                )
            assert invocation.conversation.external_id == external_id
        assert not agent.driven_sessions
        assert not agent.pendings
    records = [
        json.loads(line)
        for line in (tmp_path / "custom-requests.jsonl").read_text().splitlines()
    ]
    assert [record["message"]["method"] for record in records] == ["initialize"]


@pytest.mark.parametrize("catalog", ["grouped", "flat"])
async def test_harness_efforts_follow_model_and_reach_new_and_loaded_sessions(
    custom_provider: AcpProvider,
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
    catalog: str,
) -> None:
    provider = AcpProvider.model_validate(
        {
            **custom_provider.model_dump(),
            "env": {**custom_provider.env, "ACP_TEST_EFFORTS": catalog},
        }
    )
    app = Octomate(config=OctomateConfig(auth=auth_config()))
    agent = app.connect(
        AcpAgentTentacle(
            "custom",
            app,
            config=AcpAgentConfig(provider=provider),
            deps=app.managers,
        )
    )
    user = await a_user("alice")
    sender = await app.users.link_verified_profile(agent.id, user.username, user)
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id=agent.id,
            chat_type="thread",
            chat_id=str(user.id),
            channel_thread_id=uuid7().hex,
        )
    )
    conversation = await agent.resolve_conversation(
        thread.id, conversation_address=thread.key.address(sender.channel_user_id)
    )
    async with agent:
        assert {
            route.model: route.meta.efforts
            for route in agent.info(agent.catalog).routes
        } == {
            "fast": ("low", "medium", "high"),
            "careful": ("high", "max"),
        }
        assert agent.catalog.default_model == "fast"
        assert {
            route.model: route.meta.default_effort
            for route in agent.info(agent.catalog).routes
        } == {
            "fast": "low" if catalog == "grouped" else None,
            "careful": None,
        }
        for model, explicit, stored, expected in [
            ("careful", "max", "high", "max"),
            ("fast", None, "low", "low"),
            (None, "medium", "low", None),
            ("fast", None, None, None),
        ]:
            await app.conversations.set_effort(conversation, stored)
            async with invocation_for(
                agent,
                model=model,
                effort=explicit,
                conversation_address=thread.key.address(sender.channel_user_id),
                thread_id=thread.id,
                owner_id=sender.user_id,
            ) as invocation:
                result = await agent.run(
                    "hello",
                    conversation_address=thread.key.address(sender.channel_user_id),
                    invocation=invocation,
                    interactive=False,
                )
            assert result.output == "custom harness answer"
            requests = [
                json.loads(line)["message"]
                for line in (tmp_path / "custom-requests.jsonl")
                .read_text()
                .splitlines()
            ]
            settings = [
                item["params"]
                for item in requests
                if item.get("method") == "session/set_config_option"
            ]
            assert [
                item["value"] for item in settings if item["configId"] == "deliberation"
            ] == ([] if expected is None else [expected])
            if model == "careful":
                assert [item["configId"] for item in settings] == [
                    "engine",
                    "deliberation",
                ]
            assert requests[1]["method"] == (
                "session/new" if model == "careful" else "session/load"
            )
        with pytest.raises(ValueError, match="does not take effort"):
            async with invocation_for(
                agent,
                conversation_address=thread.key.address(sender.channel_user_id),
                thread_id=thread.id,
                owner_id=sender.user_id,
                model="fast",
                effort="max",
            ) as invocation:
                await agent.run(
                    "hello",
                    conversation_address=thread.key.address(sender.channel_user_id),
                    invocation=invocation,
                    interactive=False,
                )


async def test_public_endpoint_drives_custom_harness(
    custom_provider: AcpProvider,
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    app = Octomate(config=OctomateConfig(auth=auth_config()))
    agent = app.connect(
        AcpAgentTentacle(
            "custom",
            app,
            config=AcpAgentConfig(provider=custom_provider),
            deps=app.managers,
        )
    )
    app.connect(AcpChannelTentacle("entry", app))
    user = await a_user("alice")
    root = tmp_path / "project"
    root.mkdir()
    project = a_project(root, name="primary", owner_id=user.id)
    await a_registry(project)
    app.state.acp_cwd = str(project.root)
    assert app.auth is not None
    key = await app.auth.create_api_key(user.id, name="test", scopes=["acp"])
    assert key.bearer is not None
    client = TestClient(
        app, headers={"Authorization": f"Bearer {key.bearer.get_secret_value()}"}
    )
    with client:
        assert client.portal is not None
        with (
            client.portal.wrap_async_context_manager(agent),
            client.websocket_connect("/api/acp") as socket,
        ):
            initialize(socket)
            session_id = new_session(socket)
            frames = rpc(
                socket,
                "session/set_config_option",
                {
                    "sessionId": session_id,
                    "configId": "model",
                    "value": "custom:careful",
                },
            )
            assert "result" in frames[-1]
            socket.send_json(
                {
                    "jsonrpc": "2.0",
                    "id": "prompt",
                    "method": "session/prompt",
                    "params": {
                        "sessionId": session_id,
                        "prompt": [{"type": "text", "text": "hello"}],
                    },
                }
            )
            while (frame := socket.receive_json()).get(
                "method"
            ) != "session/request_permission":
                assert frame.get("id") != "prompt", frame
            socket.send_json(
                {
                    "jsonrpc": "2.0",
                    "id": frame["id"],
                    "result": {"outcome": {"outcome": "selected", "optionId": "allow"}},
                }
            )
            while (frame := socket.receive_json()).get("id") != "prompt":
                pass
            assert frame["result"] == {"stopReason": "end_turn"}
    async with async_session() as session:
        [conversation] = await session.list(Conversation)
        [run] = await session.list(AgentRun)
        assert str(conversation.thread_id) == session_id
        assert conversation.agent_tentacle_id == "custom"
        assert run.model_name == "careful"
        assert len(await session.list(ThreadMessage)) == 2
    assert not app.active_reflexes
    assert not agent.pendings


@pytest.mark.parametrize("gateway", [True, False])
async def test_harness_without_http_mcp(
    custom_provider: AcpProvider,
    in_memory_engine: AsyncEngine,
    gateway: bool,
) -> None:
    provider = AcpProvider.model_validate(
        {
            **custom_provider.model_dump(),
            "env": {**custom_provider.env, "ACP_TEST_HTTP": "0"},
        }
    )
    app = Octomate(config=OctomateConfig(auth=auth_config()))
    agent = app.connect(
        AcpAgentTentacle(
            "custom",
            app,
            config=AcpAgentConfig(provider=provider, gateway=gateway),
            deps=app.managers,
        )
    )
    user = await a_user("alice")
    sender = await app.users.link_verified_profile(agent.id, user.username, user)
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id=agent.id,
            chat_type="thread",
            chat_id=str(user.id),
            channel_thread_id=uuid7().hex,
        )
    )
    async with agent:
        if gateway:
            with pytest.raises(ValueError, match="must support HTTP MCP"):
                async with invocation_for(
                    agent,
                    conversation_address=thread.key.address(sender.channel_user_id),
                    thread_id=thread.id,
                    owner_id=sender.user_id,
                ) as invocation:
                    await agent.run(
                        "hello",
                        invocation=invocation,
                        conversation_address=thread.key.address(sender.channel_user_id),
                    )
            return
        async with invocation_for(
            agent,
            conversation_address=thread.key.address(sender.channel_user_id),
            thread_id=thread.id,
            owner_id=sender.user_id,
        ) as invocation:
            result = await agent.run(
                "hello",
                invocation=invocation,
                conversation_address=thread.key.address(sender.channel_user_id),
                interactive=False,
            )
        assert result.output == "custom harness answer"
    async with async_session() as session:
        assert not await session.list(RuntimeApiKey)


@pytest.fixture(params=["claude-agent-acp", "codex-acp"])
async def agent(
    request: pytest.FixtureRequest,
    adapter_environment: dict[str, str],
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
) -> AsyncGenerator[tuple[AcpAgentTentacle, UserProfile, Thread]]:
    provider = AcpProvider(command=request.param)
    executable = tmp_path / provider.command
    source = executable.read_text()
    executable.write_text(
        source.replace(
            'os.environ["ACP_TEST_LOG"]', repr(adapter_environment["ACP_TEST_LOG"])
        )
    )
    root = tmp_path / "project"
    root.mkdir()
    (root / "README.md").write_text("ACP test workspace\n")
    app = Octomate(config=OctomateConfig(auth=auth_config()))
    user = await a_user("alice")
    app.workspaces.projects = await a_registry(
        a_project(root, name="project", owner_id=user.id)
    )
    tentacle = app.connect(
        AcpAgentTentacle(
            id="acp",
            octomate=app,
            config=AcpAgentConfig(provider=provider),
            deps=app.managers,
        )
    )
    sender = await app.users.link_verified_profile(tentacle.id, user.username, user)
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id=tentacle.id,
            chat_type="thread",
            chat_id=str(user.id),
            channel_thread_id=uuid7().hex,
        ),
        project=await app.projects.get(user.id, name="project"),
        owner_id=user.id,
    )
    async with listening(app):
        yield tentacle, sender, thread


@pytest.mark.parametrize(
    ("allowed", "stop_reason"),
    [(True, "end_turn"), (False, "end_turn"), (True, "cancelled")],
)
async def test_reflex_owns_dispatch_and_history(
    agent: tuple[AcpAgentTentacle, UserProfile, Thread],
    adapter_environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    allowed: bool,
    stop_reason: str,
) -> None:
    tentacle, sender, thread = agent
    tentacle.config.provider.env["ACP_TEST_STOP_REASON"] = SecretStr(stop_reason)
    app = tentacle.octomate
    kick = Mock(wraps=app.nerves.signals.dispatch)
    monkeypatch.setattr(app.nerves.signals, "dispatch", kick)
    message = MessageEvent(
        tentacle_id=tentacle.id,
        chat_type="thread",
        chat_id=thread.chat_id,
        channel_thread_id=thread.channel_thread_id,
        user_id=sender.channel_user_id,
        sender=sender,
        message_id=uuid7().hex,
        segments=[TextSegment(data={"text": "hello from the reflex"})],
    )
    [inbound] = await app.threads.record_inbounds([message])
    async with app.nerves.events.subscribe(ThreadTopic(thread.key)) as stream:
        await publish_signal(
            app,
            DrivenAwakeSignal([message], agent_id=tentacle.id, trigger_message=inbound),
        )
        seen = []
        async for impulse in stream:
            seen.append(impulse.event)
            if isinstance(impulse.event, ActionBatchEvent):
                batch = impulse.event
                response = DeferredActionBatchResponse(
                    batch_id=UUID(batch.batch_id),
                    responder_id=sender.channel_user_id,
                    approvals={batch.approvals[0].id: allowed},
                )
                assert await publish_signal(app, response) is None
            if isinstance(impulse.event, ReflexAsleepEvent):
                break
    outcome = "cancelled" if stop_reason == "cancelled" else "completed"
    assert [event.output for event in seen if isinstance(event, RunResultEvent)] == (
        [] if outcome == "cancelled" else ["x" * 100_000]
    )
    assert not any(isinstance(event, RunErrorEvent) for event in seen)
    assert kick.call_count == 2  # The prompt and its live approval; no broker kick.
    assert sum(isinstance(event, RunStartedEvent) for event in seen) == 1
    assert sum(isinstance(event, RunReadyEvent) for event in seen) == 1
    assert [
        event.outcome
        for event in seen
        if isinstance(event, RunEndedEvent | ReflexAsleepEvent)
    ] == [outcome, outcome]
    assert not app.active_reflexes
    assert not tentacle.pendings
    assert not tentacle.driven_sessions
    async with async_session() as session:
        [stored_thread] = await session.list(Thread)
        [conversation] = await session.list(Conversation)
        [run] = await session.list(AgentRun)
        assert stored_thread.id == thread.id
        assert conversation.thread_id == thread.id
        assert conversation.agent_tentacle_id == tentacle.id
        assert conversation.external_id == "native-1"
        assert run.conversation_id == conversation.id
        assert len(run.messages) == 2
        assert run.messages[0].metadata is not None
        assert run.messages[0].metadata["stop_reason"] == stop_reason
        assert len(await session.list(ThreadMessage)) == 2
        bindings = await session.list(MessageBinding)
        assert {binding.kind for binding in bindings} == {
            "request_source",
            "assistant_reply",
        }
        assert all(binding.run_id == run.id for binding in bindings)
        [key] = await session.list(RuntimeApiKey)
        assert key.revoked_at is None
    log = await AsyncPath(adapter_environment["ACP_TEST_LOG"]).read_text()
    messages = [json.loads(line)["message"] for line in log.splitlines()]
    assert not any(item.get("method") == "session/cancel" for item in messages)
    initialize = messages[0]["params"]
    assert not initialize.get("clientCapabilities", {}).get("terminal", False)
    new = next(
        item["params"] for item in messages if item.get("method") == "session/new"
    )
    assert sender.user_id is not None
    project = await thread.project
    if project is not None:
        volume = await app.volumes.get(sender.user_id, project.volume_id)
    else:
        volume = await app.volumes.get(
            sender.user_id, thread_id=thread.id, usage="tree"
        )
    assert volume is not None
    assert new["cwd"] == str(volume.path)
    [mcp] = new["mcpServers"]
    headers = {item["name"]: item["value"] for item in mcp["headers"]}
    assert headers[CONVERSATION_HEADER] == str(conversation.id)
    token = headers["Authorization"].removeprefix("Bearer ")
    assert await app.bearers.owner(token, scope="mcp") is not None
    prompt = next(
        item["params"] for item in messages if item.get("method") == "session/prompt"
    )
    text = "\n".join(
        part["text"] for part in prompt["prompt"] if part["type"] == "text"
    )
    assert "hello from the reflex" in text
    assert "Persistent dependency storage:" in text
    reply = next(item for item in messages if item.get("id") == "permission")
    assert reply["result"]["outcome"] == (
        {"outcome": "selected", "optionId": "yes"}
        if allowed
        else {"outcome": "cancelled"}
    )


async def test_negotiated_checklists_reach_the_stream_and_run_history(
    agent: tuple[AcpAgentTentacle, UserProfile, Thread],
    adapter_environment: dict[str, str],
) -> None:
    tentacle, sender, thread = agent
    address = thread.key.address(sender.channel_user_id)
    updates = [
        {
            "sessionUpdate": "plan_update",
            "plan": {
                "type": "items",
                "planId": key,
                "entries": [
                    {"content": key, "status": "completed", "priority": "medium"}
                ],
            },
        }
        for key in ("a", "b", "c")
    ]
    updates.append({"sessionUpdate": "plan_removed", "planId": "b"})
    tentacle.config.provider.env["ACP_TEST_UPDATES"] = SecretStr(json.dumps(updates))
    async with (
        invocation_for(
            tentacle,
            conversation_address=address,
            thread_id=thread.id,
            owner_id=sender.user_id,
        ) as invocation,
        tentacle.run_stream_events(
            "work",
            invocation=invocation,
            conversation_address=address,
            interactive=False,
        ) as stream,
    ):
        snapshots = [
            event async for event in stream if isinstance(event, TodoSnapshotEvent)
        ]
    log = await AsyncPath(adapter_environment["ACP_TEST_LOG"]).read_text()
    initialize = json.loads(log.splitlines()[0])["message"]["params"]
    assert initialize["clientCapabilities"]["plan"] == {}
    assert [event.checklist_id for event in snapshots] == ["a", "b", "c", "b"]
    assert snapshots[-1].items == ()
    assert all(
        event.conversation_id == invocation.conversation.id for event in snapshots
    )
    messages = await tentacle.deps.conversations.history(invocation.conversation.id)
    saved = messages[-1].metadata
    assert saved is not None
    assert isinstance(saved["updates"], list)
    assert saved["updates"][:4] == updates
    assert saved["todo_snapshots"] == [
        snapshots[i].model_dump(mode="json") for i in (0, 3, 2)
    ]


async def test_direct_runs_reopen_the_conversation_without_dispatch(
    agent: tuple[AcpAgentTentacle, UserProfile, Thread],
    adapter_environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tentacle, sender, thread = agent
    app = tentacle.octomate
    kick = Mock()
    monkeypatch.setattr(app.nerves.signals, "dispatch", kick)
    for prompt in ("first", "second"):
        async with invocation_for(
            tentacle,
            conversation_address=thread.key.address(sender.channel_user_id),
            thread_id=thread.id,
            owner_id=sender.user_id,
        ) as invocation:
            result = await tentacle.run(
                prompt,
                invocation=invocation,
                conversation_address=thread.key.address(sender.channel_user_id),
                interactive=False,
            )
        assert result.output == "x" * 100_000
    kick.assert_not_called()
    async with async_session() as session:
        assert len(await session.list(Thread)) == 1
        [conversation] = await session.list(Conversation)
        assert conversation.external_id == "native-1"
        assert len(await session.list(AgentRun)) == 2
        assert not await session.list(ThreadMessage)
        [key] = await session.list(RuntimeApiKey)
        assert key.revoked_at is None
        assert key.scopes == ["mcp"]
    log = await AsyncPath(adapter_environment["ACP_TEST_LOG"]).read_text()
    messages = [json.loads(line)["message"] for line in log.splitlines()]
    assert [item.get("method") for item in messages[:3]] == [
        "initialize",
        "session/load",
        "session/prompt",
    ]
    assert messages[1]["params"]["sessionId"] == "native-1"


@pytest.mark.parametrize("target", ["thread", "invocation"])
async def test_cancel_settles_provider_and_keeps_partial_history(
    agent: tuple[AcpAgentTentacle, UserProfile, Thread],
    adapter_environment: dict[str, str],
    target: str,
) -> None:
    tentacle, sender, thread = agent
    app = tentacle.octomate
    message = MessageEvent(
        tentacle_id=tentacle.id,
        chat_type="thread",
        chat_id=thread.chat_id,
        channel_thread_id=thread.channel_thread_id,
        user_id=sender.channel_user_id,
        sender=sender,
        message_id=uuid7().hex,
        segments=[TextSegment(data={"text": "wait for approval"})],
    )
    [inbound] = await app.threads.record_inbounds([message])
    async with app.nerves.events.subscribe(ThreadTopic(thread.key)) as stream:
        await publish_signal(
            app,
            DrivenAwakeSignal([message], agent_id=tentacle.id, trigger_message=inbound),
        )
        async for impulse in stream:
            if isinstance(impulse.event, ActionBatchEvent):
                break
        [(_, invocation_id)] = app.invocations.interruptions
        await publish_signal(
            app,
            AsleepSignal(thread=thread.key)
            if target == "thread"
            else AsleepSignal(invocation_id=invocation_id),
        )
        await settled(stream)
    assert not app.active_reflexes
    assert not tentacle.pendings
    assert not tentacle.driven_sessions
    async with async_session() as session:
        [run] = await session.list(AgentRun)
        assert run.messages[0].metadata is not None
        assert run.messages[0].metadata["stop_reason"] == "cancelled"
        [batch] = await session.list(DeferredActionBatch)
        assert batch.status == "expired"
        assert len(run.messages) == 2
        assert len(await session.list(ThreadMessage)) == 2
        [key] = await session.list(RuntimeApiKey)
        assert key.revoked_at is None
        assert key.scopes == ["mcp"]
    log = await AsyncPath(adapter_environment["ACP_TEST_LOG"]).read_text()
    assert any(
        json.loads(line)["message"].get("method") == "session/cancel"
        for line in log.splitlines()
    )

    continued = message.model_copy(
        update={
            "message_id": uuid7().hex,
            "segments": [TextSegment(data={"text": "Continue"})],
        }
    )
    [inbound] = await app.threads.record_inbounds([continued])
    async with app.nerves.events.subscribe(ThreadTopic(thread.key)) as stream:
        await publish_signal(
            app,
            DrivenAwakeSignal(
                [continued], agent_id=tentacle.id, trigger_message=inbound
            ),
        )
        async for impulse in stream:
            event = impulse.event
            if isinstance(event, ActionBatchEvent):
                await publish_signal(
                    app,
                    DeferredActionBatchResponse(
                        batch_id=UUID(event.batch_id),
                        responder_id=sender.channel_user_id,
                        approvals={event.approvals[0].id: True},
                    ),
                )
            if isinstance(event, ReflexAsleepEvent):
                assert event.outcome == "completed"
                break
    async with async_session() as session:
        [conversation] = await session.list(Conversation)
        assert conversation.external_id == "native-1"
        assert len(await session.list(AgentRun)) == 2
    log = await AsyncPath(adapter_environment["ACP_TEST_LOG"]).read_text()
    assert any(
        json.loads(line)["message"].get("method") == "session/load"
        for line in log.splitlines()
    )


async def test_conversation_cannot_cross_threads(
    agent: tuple[AcpAgentTentacle, UserProfile, Thread],
    adapter_environment: dict[str, str],
) -> None:
    tentacle, sender, thread = agent
    other = await tentacle.deps.threads.ensure(
        ThreadKey(
            channel_tentacle_id=tentacle.id,
            chat_type="thread",
            chat_id="other",
            channel_thread_id=uuid7().hex,
        )
    )
    conversation = await tentacle.deps.conversations.ensure(
        other.id, agent_tentacle_id=tentacle.id
    )
    with pytest.raises(ValueError, match="does not belong"):
        async with invocation_for(
            tentacle,
            conversation_address=thread.key.address(sender.channel_user_id),
            thread_id=thread.id,
            conversation_id=conversation.id,
            owner_id=sender.user_id,
        ) as invocation:
            await tentacle.run(
                "wrong thread",
                invocation=invocation,
                conversation_address=thread.key.address(sender.channel_user_id),
            )
    assert not await AsyncPath(adapter_environment["ACP_TEST_LOG"]).exists()


async def test_provider_failure_preserves_partial_run_and_reusable_key(
    agent: tuple[AcpAgentTentacle, UserProfile, Thread],
    tmp_path: Path,
) -> None:
    tentacle, sender, thread = agent
    executable = AsyncPath(tmp_path / tentacle.config.provider.command)
    source = await executable.read_text()
    await executable.write_text(
        source.replace(
            'send({"id": pending[0], "result": result})',
            'send({"id": pending[0], "error": {"code": -32603, "message": "provider failed"}})',
        )
    )
    with pytest.raises(acp.RequestError, match="provider failed"):
        async with invocation_for(
            tentacle,
            conversation_address=thread.key.address(sender.channel_user_id),
            thread_id=thread.id,
            owner_id=sender.user_id,
        ) as invocation:
            await tentacle.run(
                "fail after a partial answer",
                invocation=invocation,
                conversation_address=thread.key.address(sender.channel_user_id),
                interactive=False,
            )
    assert not tentacle.driven_sessions
    assert not tentacle.pendings
    async with async_session() as session:
        [run] = await session.list(AgentRun)
        assert run.messages[0].metadata is not None
        error = run.messages[0].metadata["error"]
        assert isinstance(error, str)
        assert "provider failed" in error
        assert len(run.messages) == 2
        [partial] = await session.list(ThreadMessage)
        assert partial.direction == "outbound"
        [binding] = await session.list(MessageBinding)
        assert binding.kind == "assistant_reply"
        assert binding.run_id == run.id
        [key] = await session.list(RuntimeApiKey)
        assert key.revoked_at is None
        assert key.scopes == ["mcp"]


async def test_shutdown_cancels_pending_live_waiters(
    agent: tuple[AcpAgentTentacle, UserProfile, Thread],
) -> None:
    tentacle, _sender, _thread = agent
    future: asyncio.Future[DeferredActionBatchResponse] = (
        asyncio.get_running_loop().create_future()
    )
    tentacle.pendings[uuid7()] = future

    await tentacle.__aexit__()

    assert future.cancelled()
    assert not tentacle.pendings
