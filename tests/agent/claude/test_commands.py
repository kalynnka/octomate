"""Claude's initialization metadata supplies the scoped command catalog.

The fixture retains selected initialize entries from SDK 0.2.152 / CLI 2.1.259.
Capture by connecting without query() in a temporary cwd and CLAUDE_CONFIG_DIR,
with strict_mcp_config and extra_args safe-mode/no-session-persistence enabled.
A .claude/commands/fixture-review.md with description "Review the fixture
workspace" and argument-hint "[target]" appears only when safe-mode is removed,
even with setting_sources=["project"]. No model prompt was sent in either case.
"""

import asyncio
from dataclasses import replace
from pathlib import Path
from types import TracebackType
from unittest.mock import AsyncMock, MagicMock

import pytest
from claude_agent_sdk import ClaudeAgentOptions
from pydantic import TypeAdapter
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config.agents import ClaudeCodeConfig
from octomate.schemas.commands import CommandContext, CommandDescriptor
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.types.json import JsonObject
from tentacles.claude import ClaudeTentacle
from tentacles.claude import ink as claude_ink
from tentacles.claude.catalog import ClaudeCommandDescriptor, ClaudeServerInfo


@pytest.fixture
def payload() -> JsonObject:
    fixture = TypeAdapter[JsonObject](JsonObject).validate_json(
        (Path(__file__).parent / "fixtures/claude_initialize_commands.json").read_text()
    )
    info = fixture["initialize"]
    assert isinstance(info, dict)
    return info


@pytest.fixture
def client(payload: JsonObject, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.get_server_info.return_value = payload
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", MagicMock(return_value=client))
    return client


@pytest.fixture
def agent(client: AsyncMock) -> ClaudeTentacle:
    host = Octomate()
    return ClaudeTentacle(
        host,
        auth=host.auth,
        config=ClaudeCodeConfig(),
        commands=host.commands,
        projects=host.projects,
        threads=host.threads,
        files=host.files,
        conversations=host.conversations,
        deferred_actions=host.deferred_actions,
        workspaces=host.workspaces,
        users=host.users,
        bearers=host.bearers,
        mcp=host.mcp,
    )


@pytest.fixture
def context(tmp_path: Path) -> CommandContext:
    return CommandContext(
        agent_id="claude",
        user_id=uuid7(),
        address=ChannelAddress("web", "thread", "chat", "user", "composer"),
        cwd=tmp_path,
        conversation=Conversation(thread_id=uuid7(), agent_tentacle_id="claude"),
        model="selected-model",
        permission_mode="plan",
    )


def test_captured_commands_keep_native_metadata_and_are_hashable(
    payload: JsonObject,
) -> None:
    info = ClaudeServerInfo.model_validate(payload)
    assert info.commands is not None
    descriptors = {command.id: command for command in info.commands}
    assert descriptors["debug"].argument_hint == "[issue description]"
    assert descriptors["context"].argument_hint == ""
    command = descriptors["clear"]
    assert command.name == "clear"
    assert command.aliases == ("reset", "new")
    assert command.accepts_attachments is None
    assert len(set(info.commands)) == 3
    assert (
        ClaudeCommandDescriptor.model_validate_json(command.model_dump_json())
        == command
    )
    assert CommandDescriptor.model_validate(command.model_dump()).name == "clear"
    commands = payload["commands"]
    assert isinstance(commands, list)
    assert command.description == next(
        item["description"]
        for item in commands
        if isinstance(item, dict) and item["name"] == "clear"
    )


@pytest.mark.parametrize("resumed", [False, True])
async def test_host_inspection_uses_a_fresh_session_in_a_temporary_directory(
    agent: ClaudeTentacle,
    context: CommandContext,
    client: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    resumed: bool,
) -> None:
    conversation = context.conversation
    assert conversation is not None
    conversation.external_id = str(uuid7()) if resumed else None
    directories: list[Path] = []

    def create(*, options: ClaudeAgentOptions) -> AsyncMock:
        assert options.cwd is not None
        cwd = Path(options.cwd)
        assert cwd != context.cwd
        assert cwd.is_dir()
        assert not any(cwd.iterdir())
        directories.append(cwd)
        assert options.model is None
        assert options.permission_mode is None
        assert not options.add_dirs
        assert options.strict_mcp_config
        assert options.mcp_servers == {}
        assert options.plugins == []
        assert options.setting_sources is None
        assert options.extra_args == {"safe-mode": None, "no-session-persistence": None}
        assert options.resume is None
        assert options.session_id
        assert options.session_id != conversation.external_id
        return client

    factory = MagicMock(side_effect=create)
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", factory)

    async def leave(
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool:
        assert agent.driven_sessions
        return False

    client.__aexit__.side_effect = leave
    catalog = await agent.discover_commands(context)
    assert catalog.status == "ready"
    assert len(catalog.descriptors) == 5
    assert catalog.limitations
    assert agent.driven_sessions == {}
    client.query.assert_not_called()
    client.receive_response.assert_not_called()
    assert agent.ink.live_clients == {}
    assert len(factory.call_args_list) == 1
    assert not directories[0].exists()


async def test_host_settings_are_disabled_only_when_advertised(
    agent: ClaudeTentacle,
    context: CommandContext,
    client: AsyncMock,
    payload: JsonObject,
) -> None:
    client.get_server_info.return_value = {
        **payload,
        "commands": [
            {"name": name, "description": f"Native {name}"}
            for name in (
                "model",
                "effort",
                "plan",
                "permissions",
                "fork",
                "resume",
                "context",
                "clear",
                "plugin:review",
            )
        ],
    }
    catalog = await agent.discover_commands(context)
    descriptors = {entry.id: entry for entry in catalog.descriptors}
    assert set(descriptors) == {
        "model",
        "effort",
        "plan",
        "permissions",
        "fork",
        "resume",
        "context",
        "clear",
        "plugin:review",
    }
    assert {
        name for name, entry in descriptors.items() if entry.unavailable_reason
    } == {"model", "effort", "permissions", "resume"}
    assert all(
        entry.unavailable_kind == "unsupported"
        for entry in descriptors.values()
        if entry.unavailable_reason
    )
    assert descriptors["clear"].description == "Native clear"
    client.query.assert_not_called()


@pytest.mark.parametrize("has_path", [False, True])
async def test_probe_never_prepares_a_missing_workspace(
    agent: ClaudeTentacle,
    context: CommandContext,
    client: AsyncMock,
    payload: JsonObject,
    has_path: bool,
) -> None:
    assert context.cwd is not None
    assert context.conversation is not None
    context.conversation.external_id = str(uuid7())
    payload["commands"] = [
        {"name": "compact", "description": "Summarize the conversation"}
    ]
    missing = context.cwd / "not-created"
    catalog = await agent.discover_commands(
        replace(context, cwd=missing if has_path else None)
    )
    assert catalog.status == "ready"
    assert {entry.id for entry in catalog.descriptors} == {"compact", "plan", "fork"}
    assert catalog.limitations
    assert not missing.exists()
    client.get_server_info.assert_awaited_once()


@pytest.mark.parametrize("commands", [None, [], [{"name": "broken"}]])
async def test_absent_empty_and_malformed_catalogs_are_distinct(
    agent: ClaudeTentacle,
    context: CommandContext,
    client: AsyncMock,
    payload: JsonObject,
    commands: list[JsonObject] | None,
) -> None:
    if commands is None:
        payload.pop("commands")
    else:
        payload["commands"] = [*commands]
    catalog = await agent.discover_commands(context)
    assert catalog.status == ("failed" if commands else "ready")
    assert {entry.id for entry in catalog.descriptors} == (
        set() if commands else {"plan", "fork"}
    )
    if commands is None:
        assert catalog.limitations
    client.__aexit__.assert_awaited_once()


async def test_permission_default_follows_the_initialize_response(
    agent: ClaudeTentacle, payload: JsonObject
) -> None:
    payload["current_permission_mode"] = "plan"
    await agent.discover_models()
    assert agent.info.default_permission_mode == "plan"

    del payload["current_permission_mode"]
    await agent.discover_models()
    assert agent.info.default_permission_mode is None


async def test_conversations_share_commands_until_the_host_runtime_is_reinspected(
    agent: ClaudeTentacle,
    context: CommandContext,
    client: AsyncMock,
    payload: JsonObject,
    tmp_path: Path,
) -> None:
    other = replace(
        context, user_id=uuid7(), cwd=tmp_path / "other", conversation=None, model=None
    )
    first, second = await asyncio.gather(
        agent.discover_commands(context), agent.discover_commands(other)
    )
    assert len(first.descriptors) == 5
    assert second.context.matches(other)
    assert first.descriptors == second.descriptors
    payload["commands"] = [
        {"name": "changed", "description": "Changed", "argumentHint": "raw"}
    ]
    refreshed = await agent.discover_commands(context, refresh=True)
    assert refreshed.descriptors == first.descriptors
    client.get_server_info.assert_awaited_once()

    await agent.discover_models()
    catalog = await agent.discover_commands(other)
    assert {command.name for command in catalog.descriptors} == {
        "changed",
        "plan",
        "fork",
    }
    assert client.get_server_info.await_count == 2
    assert client.__aexit__.await_count == 2
    client.query.assert_not_called()


async def test_runtime_lifecycle_invalidates_cached_commands(
    agent: ClaudeTentacle,
    context: CommandContext,
) -> None:
    await agent.discover_commands(context)
    assert agent.octomate.commands.catalogs
    async with agent:
        assert not agent.octomate.commands.catalogs
        await agent.discover_commands(context)
        assert agent.octomate.commands.catalogs
    assert not agent.octomate.commands.catalogs
    assert agent.server_info is None


async def test_probe_cancellation_closes_client_and_releases_native_claim(
    agent: ClaudeTentacle,
    context: CommandContext,
    client: AsyncMock,
) -> None:
    entered = asyncio.Event()

    async def pending() -> None:
        entered.set()
        await asyncio.Event().wait()

    client.get_server_info.side_effect = pending
    task = asyncio.create_task(agent.discover_commands(context))
    await asyncio.wait_for(entered.wait(), timeout=2)
    await agent.octomate.commands.close()
    with pytest.raises(asyncio.CancelledError):
        await task
    client.__aexit__.assert_awaited_once()
    assert agent.driven_sessions == {}
