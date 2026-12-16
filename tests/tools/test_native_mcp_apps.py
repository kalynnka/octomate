"""Native MCP results can arrive well before the transcript that owns them."""

import pytest
from fastmcp import Client
from fastmcp.apps.config import UI_MIME_TYPE
from pydantic import AnyHttpUrl

from octomate.config import ClaudeCodeConfig
from octomate.config.agents import CodexConfig
from octomate.database import async_session
from octomate.events import ArtifactAvailableEvent
from octomate.nerve import ThreadTopic
from octomate.schemas.artifacts import McpAppArtifact, McpAppView
from octomate.schemas.thread import MessageBinding, ThreadArtifact, ThreadKey
from octomate.tentacles.claude import ClaudeTentacle
from octomate.tentacles.codex import CodexTentacle
from octomate.types.json import JsonObject
from tests.agent.claude import test_tailer as claude
from tests.agent.codex import test_native_ingest as codex
from tests.support.agents import FakeAgent
from tests.support.nerve import held
from tests.support.users import a_user
from tests.tools.test_mcp_app_capture import AppTurn
from tests.tools.test_mcp_app_capture import app_turn as app_turn
from tests.tools.test_mcp_manager import connected

TOOL = "personal_diagrams_draw"


@pytest.fixture
def native_turn(app_turn: AppTurn) -> AppTurn:
    app_turn.scope.native = True
    app_turn.scope.thread_id = None
    app_turn.scope.conversation_address = None
    return app_turn


async def test_agent_without_capture_support_ignores_known_metadata(
    native_turn: AppTurn,
) -> None:
    t = native_turn
    agent = FakeAgent(id="claude", octomate=t.host)
    t.scope.current_agent_id = agent.id
    t.scope.agents = {agent.id: agent}
    async with connected(t.host.mcp, t.upstream), Client(t.server) as client:
        result = await client.call_tool_mcp(
            TOOL, {"xml": "diagram"}, meta={"claudecode/toolUseId": "toolu-1"}
        )
    assert result.meta is not None
    assert result.meta["uiOnly"] == {"state": "preserved"}
    assert "octomate/captureId" not in result.meta
    assert t.calls == ["diagram"]
    async with async_session() as session:
        assert await session.count(McpAppArtifact) == 0


@pytest.mark.parametrize("history_mode", ["paginated", "legacy"])
@pytest.mark.parametrize(
    "case",
    [
        "direct",
        "wrapped",
        "wrong_item",
        "wrong_session",
        "wrong_turn",
        "wrong_event_turn",
        "other_server",
        "missing_meta",
    ],
)
async def test_codex_app_capture_survives_upload_and_replay(
    native_turn: AppTurn, history_mode: str, case: str
) -> None:
    t = native_turn
    agent = CodexTentacle(
        t.host,
        config=CodexConfig(),
        habitats=t.host.habitats["native"],
        commands=t.host.commands,
        projects=t.host.projects,
        threads=t.host.threads,
        files=t.host.files,
        conversations=t.host.conversations,
        deferred_actions=t.host.deferred_actions,
        workspaces=t.host.workspaces,
        users=t.host.users,
        bearers=t.host.bearers,
        auth=t.host.auth,
        gateway_manager=t.host.gateway,
    )
    t.scope.current_agent_id = agent.id
    t.scope.agents = {agent.id: agent}
    t.host.config.artifacts.sandbox_origin = AnyHttpUrl("https://sandbox.example")

    @t.upstream.resource("ui://diagrams/app.html", mime_type=UI_MIME_TYPE)
    def view() -> str:
        return "<html>Diagram</html>"

    wrapped = case in {"wrapped", "wrong_item"}
    kind = "custom_tool_call" if wrapped else "function_call"
    records = [
        codex.event(1, "task_started", turn_id=codex.TURN_ID),
        codex.event(2, "user_message", message="Draw"),
        {
            "timestamp": "2026-07-16T10:00:03Z",
            "type": "response_item",
            "payload": {
                "type": kind,
                "id": "item",
                "call_id": "outer",
                "name": "exec" if wrapped else TOOL,
            },
        },
    ]
    calls = ["inner-1", "inner-2"] if wrapped else ["outer"]
    async with connected(t.host.mcp, t.upstream), Client(t.server) as client:
        for call_id in calls:
            result = await client.call_tool_mcp(
                TOOL,
                {"xml": "identical"},
                meta={
                    "threadId": "other"
                    if case == "wrong_session"
                    else codex.SESSION_ID,
                    "callId": call_id,
                    "itemId": "other" if case == "wrong_item" else "item",
                    "x-codex-turn-metadata": {
                        "turn_id": "other" if case == "wrong_turn" else codex.TURN_ID
                    },
                },
            )
            assert result.meta is not None
            assert "octomate/captureId" in result.meta
            turn_id = "other" if case == "wrong_event_turn" else codex.TURN_ID
            server = "other" if case == "other_server" else "octomate"
            output: JsonObject = (
                {} if case == "missing_meta" else {"_meta": result.meta}
            )
            if history_mode == "legacy":
                completed = codex.event(
                    4,
                    "mcp_tool_call_end",
                    turn_id=turn_id,
                    call_id=call_id,
                    invocation={"server": server, "tool": TOOL},
                    mcp_app_resource_uri="ui://diagrams/app.html",
                    result={"Ok": output},
                )
            else:
                completed = codex.event(
                    4,
                    "item_completed",
                    thread_id=codex.SESSION_ID,
                    turn_id=turn_id,
                    item={
                        "type": "McpToolCall",
                        "id": call_id,
                        "server": server,
                        "result": output,
                    },
                )
            records.extend([completed, completed])
        async with async_session() as session:
            assert await session.count(McpAppArtifact) == len(calls)
            assert await session.count(ThreadArtifact) == 0
        records.extend(
            [
                {
                    "timestamp": "2026-07-16T10:00:05Z",
                    "type": "response_item",
                    "payload": {
                        "type": f"{kind}_output",
                        "call_id": "outer",
                        "output": "done",
                    },
                },
                codex.event(6, "task_complete", turn_id=codex.TURN_ID),
            ]
        )
        sender = await t.host.users.native_profile("codex", t.user.username)
        assert sender is not None
        address = codex.SESSION_ADDRESS
        thread = await t.host.threads.ensure(
            ThreadKey.model_validate(address), native=True, owner_id=t.user.id
        )
        tailer = agent.session_tailer
        async with (
            t.host.nerves.events.subscribe(ThreadTopic(thread.key)) as live,
            t.host.nerves.events.publish(address) as impulses,
        ):
            for _ in range(2):
                state, _ = await tailer.attach_remote(
                    codex.SESSION_ID, codex.ROLLOUT_LABEL, sender, address, impulses
                )
                await codex.feed_records(tailer, state, records)
                tailer.detach_remote(state)
            published = [
                i.event.message_id
                for i in held(live)
                if isinstance(i.event, ArtifactAvailableEvent)
            ]
        async with async_session() as session:
            entries = await session.list(ThreadArtifact)
            assert sorted(published) == sorted(entry.id for entry in entries)
            if case not in {"direct", "wrapped"}:
                assert entries == []
                return
            assert len(entries) == len(calls)
            assert all(entry.platform_message_id is None for entry in entries)
            bindings = await session.list(
                MessageBinding,
                expressions=[
                    MessageBinding["thread_message_id"].in_([e.id for e in entries])
                ],
            )
            assert {b.tool_call_id for b in bindings} == set(calls)
            assert {b.run_id for b in bindings} == {codex.TURN_ID}
            assert len({b.model_message_id for b in bindings}) == 1
        for entry in entries:
            loaded = await t.host.artifacts.load_from_message(
                thread.id,
                entry.id,
                t.user,
                console_origin=AnyHttpUrl("https://console.example"),
            )
            assert isinstance(loaded, McpAppView)
            assert loaded.resource.html == "<html>Diagram</html>"
            invocation = loaded.artifact.invocation
            assert invocation.arguments == {"xml": "identical", "fail": False}
            assert invocation.result.structured_content == {
                "xml": "identical",
                "ready": True,
            }
            assert invocation.result.meta is not None
            assert invocation.result.meta["uiOnly"] == {"state": "preserved"}
            assert "octomate/captureId" not in invocation.result.meta
    assert t.calls == ["identical"] * len(calls)


@pytest.mark.parametrize(
    "case", ["valid", "other_owner", "wrong_call", "missing", "invalid"]
)
async def test_claude_only_links_an_owned_matching_tool_result(
    native_turn: AppTurn, case: str
) -> None:
    t = native_turn
    agent = ClaudeTentacle(
        t.host,
        config=ClaudeCodeConfig(),
        habitats=t.host.habitats["native"],
        commands=t.host.commands,
        projects=t.host.projects,
        threads=t.host.threads,
        files=t.host.files,
        conversations=t.host.conversations,
        deferred_actions=t.host.deferred_actions,
        workspaces=t.host.workspaces,
        users=t.host.users,
        bearers=t.host.bearers,
        auth=t.host.auth,
        mcp=t.host.mcp,
    )
    t.scope.current_agent_id = agent.id
    t.scope.agents = {agent.id: agent}
    meta: JsonObject = (
        {}
        if case == "missing"
        else {
            "claudecode/toolUseId": "different" if case == "wrong_call" else "toolu-1"
        }
    )
    async with connected(t.host.mcp, t.upstream), Client(t.server) as client:
        result = await client.call_tool_mcp(TOOL, {"xml": "diagram"}, meta=meta)
    assert result.meta is not None
    if case == "missing":
        assert "octomate/captureId" not in result.meta
    records: list[JsonObject] = [
        claude.prompt_record("p1", "Draw", 1),
        claude.assistant_record(
            "a1",
            2,
            [
                {
                    "type": "tool_use",
                    "id": "toolu-1",
                    "name": f"mcp__octomate__{TOOL}",
                    "input": {"xml": "diagram"},
                }
            ],
        ),
        {
            **claude.tool_result_record("p1", "a1", 3),
            "mcpMeta": {
                "_meta": {"octomate/captureId": "invalid"}
                if case == "invalid"
                else result.meta
            },
        },
    ]
    user = await a_user("other") if case == "other_owner" else t.user
    sender = await t.host.users.native_profile("claude", user.username)
    assert sender is not None
    thread = await t.host.threads.ensure(
        claude.SESSION_KEY, native=True, owner_id=user.id
    )
    address = thread.key.address(sender.channel_user_id)
    tailer = agent.session_tailer
    async with t.host.nerves.events.publish(address) as impulses:
        state, _ = await tailer.attach_remote(
            claude.SESSION_ID, claude.CLIENT_PATH, sender, address, impulses
        )
        await claude.feed_records(tailer, state, records)
        await tailer.finish_remote(state)
    async with async_session() as session:
        assert await session.count(McpAppArtifact) == int(case != "missing")
        assert await session.count(ThreadArtifact) == int(case == "valid")
