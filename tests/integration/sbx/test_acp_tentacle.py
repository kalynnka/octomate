"""Scripted ACP providers cross a real microVM's stdio and session boundary."""

import asyncio
import json
import os
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path

import acp
import anyio
import pytest
from acp import schema
from acp.utils import notify_model, request_model
from pydantic import JsonValue, SecretStr
from pydantic_ai import AgentRunResultEvent
from pydantic_ai.messages import PartStartEvent
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import AcpAgentConfig, OctomateConfig
from octomate.config.acp import AcpProvider
from octomate.config.habitat import SbxHabitatConfig
from octomate.habitat.sbx import SbxHabitat
from octomate.managers.habitat import HabitatPool
from octomate.nerve import Nerve
from octomate.schemas.habitat import InvocationScope
from octomate.schemas.thread import ThreadKey
from octomate.tentacles.acp.base import AcpAgentTentacle
from octomate.tentacles.acp.client import NativeAcpClient
from octomate.tentacles.acp.workspace import AcpWorkspace
from tests.agent.acp.test_client import Callbacks
from tests.integration.sbx import a_home_volume, cli_pids, remove_sandbox
from tests.support.invocations import invocation_for
from tests.support.managers import a_workspace_manager
from tests.support.users import a_user, auth_config


@pytest.mark.timeout(180)
async def test_terminal_callbacks_share_rpc_and_reap_children(
    sbx_cleanup: AsyncExitStack,
) -> None:
    image = os.environ.get("SBX_TEST_IMAGE")
    if not image:
        pytest.fail("Set SBX_TEST_IMAGE to the immutable SDK image reference")
    workspaces = a_workspace_manager()
    pool = HabitatPool(
        name="default",
        config=SbxHabitatConfig(image=image),
        nerve=Nerve(),
        workspaces=workspaces,
        volumes=workspaces.volumes,
    )
    scope = InvocationScope(user_id=uuid7(), conversation_id=uuid7())
    habitat = pool.residence(scope).habitat
    assert isinstance(habitat, SbxHabitat)
    sbx_cleanup.push_async_callback(remove_sandbox, habitat)
    sbx_cleanup.push_async_callback(pool.close)
    async with pool.enter(scope, uuid7(), a_home_volume(pool, scope)):
        client = AcpWorkspace(habitat, str(habitat.mount_path), session_id=str(uuid7()))
        sbx_cleanup.push_async_callback(client.close)
        rpc = await habitat.rpc()
        running = schema.CreateTerminalResponse.model_validate(
            await client.handle(
                "terminal/create",
                {
                    "sessionId": client.session_id,
                    "command": "python",
                    "args": [
                        "-u",
                        "-c",
                        "import os,time; print(os.getpid()); time.sleep(30)",
                    ],
                },
            )
        )
        terminal = client.terminals[running.terminal_id]
        with anyio.fail_after(5):
            # The child reports its guest PID through its real stdout pipe.
            while not terminal.output:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        pid = int(terminal.output)
        completed = schema.CreateTerminalResponse.model_validate(
            await client.handle(
                "terminal/create",
                {
                    "sessionId": client.session_id,
                    "command": "python",
                    "args": [
                        "-c",
                        "import os,sys; assert os.environ['PROBE']=='present'; sys.stdout.write('x'*(11*1024*1024)+'tail'); sys.exit(7)",
                    ],
                    "env": [{"name": "PROBE", "value": "present"}],
                    "outputByteLimit": 4,
                },
            )
        )
        params: dict[str, JsonValue] = {
            "sessionId": client.session_id,
            "terminalId": completed.terminal_id,
        }
        assert await client.handle("terminal/wait_for_exit", params) == {"exitCode": 7}
        output = schema.TerminalOutputResponse.model_validate(
            await client.handle("terminal/output", params)
        )
        assert output.output == "tail"
        assert output.truncated
        assert not terminal.task.done()
        params["terminalId"] = running.terminal_id
        assert await asyncio.gather(
            client.handle("terminal/kill", params),
            client.handle("terminal/kill", params),
        ) == [{}, {}]
        proof = await habitat.run(
            [
                "python",
                "-c",
                f"from pathlib import Path; assert not Path('/proc/{pid}').exists()",
            ],
            workdir=client.cwd,
        )
        assert proof.exit_code == 0, proof.stderr
        assert await habitat.rpc() is rpc
        await client.close()


@pytest.fixture
def provider(tmp_path: Path) -> AcpProvider:
    source = (Path(__file__).parents[2] / "agent/acp/fixtures/acp_agent.py").read_text()
    core_home = tmp_path / "core-acp"
    core_home.mkdir()
    return AcpProvider(
        command="python",
        args=[
            "-c",
            "import os; from pathlib import Path; "
            "os.environ['ACP_TEST_LOG'] = str(Path.home() / 'acp-requests.jsonl')\n"
            + source,
            "octomate-acp-acceptance",
        ],
        env={
            "HOME": SecretStr(str(core_home)),
            "ACP_TEST_MODELS": SecretStr("grouped"),
            "ACP_TEST_TEXT": SecretStr("guest ACP answer"),
        },
    )


@pytest.mark.timeout(600)
async def test_turns_stream_resume_and_use_guest_paths(
    provider: AcpProvider,
    in_memory_engine: AsyncEngine,
    sbx_cleanup: AsyncExitStack,
) -> None:
    image = os.environ.get("SBX_TEST_IMAGE")
    if not image:
        pytest.fail("Set SBX_TEST_IMAGE to the immutable SDK image reference")
    provider.env["ACP_TEST_PROVIDERS"] = SecretStr(
        json.dumps([{"id": "slot", "supported": ["openai-chat"], "required": True}])
    )
    host = Octomate(
        config=OctomateConfig.model_validate(
            {
                "auth": auth_config(),
                "providers": [
                    {"type": "deepseek", "name": "work", "api_key": "synthetic-private"}
                ],
            }
        )
    )
    host.habitats.pools["native"] = replace(
        host.habitats.pool("native"), config=SbxHabitatConfig(image=image)
    )
    agent = host.connect(
        AcpAgentTentacle(
            "custom",
            host,
            config=AcpAgentConfig(provider=provider),
            deps=host.managers,
        )
    )
    owner = await a_user("acp-owner")
    sender = await host.users.link_verified_profile(agent.id, owner.username, owner)
    thread = await host.threads.ensure(
        ThreadKey(
            channel_tentacle_id=agent.id,
            chat_type="thread",
            chat_id=str(owner.id),
            channel_thread_id=uuid7().hex,
        )
    )
    sandbox = (
        host.habitats.pool("native")
        .residence(InvocationScope(user_id=owner.id, conversation_id=uuid7()))
        .habitat
    )
    assert isinstance(sandbox, SbxHabitat)
    sbx_cleanup.push_async_callback(remove_sandbox, sandbox)
    sbx_cleanup.push_async_callback(host.habitats.close)
    external_id = None
    await sbx_cleanup.enter_async_context(agent)
    assert set(agent.catalog.models) == {"fast", "careful"}
    for method in ("session/new", "session/load"):
        if method == "session/load":
            await host.users.update_preferences(
                owner.id, {"agents": {agent.id: {"provider": "work"}}}
            )
        async with invocation_for(
            agent,
            conversation_address=thread.key.address(sender.channel_user_id),
            thread_id=thread.id,
            owner_id=owner.id,
        ) as invocation:
            async with agent.run_stream_events(
                "hello",
                invocation=invocation,
                conversation_address=thread.key.address(sender.channel_user_id),
                interactive=False,
            ) as stream:
                events = [event async for event in stream]
            assert any(isinstance(event, PartStartEvent) for event in events)
            assert isinstance(events[-1], AgentRunResultEvent)
            assert events[-1].result.output == "guest ACP answer"
            assert invocation.habitat.reh is sandbox.reh
            conversation = await host.conversations.get(
                invocation.conversation.id, with_runs=False
            )
            current_id = conversation.external_id
            assert current_id is not None
            if external_id is not None:
                assert current_id == external_id
            external_id = current_id
            home = invocation.workspace.home
            assert home is not None
            home = sandbox.path(home)
            raw = await sandbox.control(
                "exec", sandbox.id, "cat", str(home / "acp-requests.jsonl")
            )
            records = [json.loads(line) for line in raw.splitlines()]
            assert records[0]["cwd"] == str(invocation.cwd)
            assert records[0]["home"] == str(home)
            assert records[0]["codex_home"] is None
            messages = [record["message"] for record in records]
            assert b"synthetic-private" not in raw
            if method == "session/load":
                assert messages[2]["method"] == "providers/set"
                assert messages[2]["params"]["headers"]["Authorization"].startswith(
                    "Bearer "
                )
            else:
                assert not any(
                    message.get("method") == "providers/set" for message in messages
                )
            request = next(
                item["params"] for item in messages if item.get("method") == method
            )
            assert request["cwd"] == str(invocation.cwd)
            server = request["mcpServers"][0]
            assert server["url"].startswith("http://127.0.0.1:")
            assert server["url"] == sandbox.reh.gateways[invocation.conversation.id].url
            assert server["headers"] == []
            reply = next(item for item in messages if item.get("id") == "permission")
            assert reply["result"]["outcome"] == {"outcome": "cancelled"}
            assert (
                await sandbox.control("exec", sandbox.id, "uname", "-s") == b"Linux\n"
            )
            await sandbox.control(
                "exec",
                sandbox.id,
                "timeout",
                "5",
                "sh",
                "-c",
                'while test -d "/proc/$1"; do sleep 0.05; done',
                "sh",
                str(records[0]["pid"]),
            )
            assert not await cli_pids(
                sandbox, argument_pattern="octomate-acp-acceptanc[e]"
            )


@pytest.mark.timeout(600)
@pytest.mark.parametrize("cancel", [False, True])
async def test_permission_and_cancellation_cross_guest_stdio(
    provider: AcpProvider, sbx_cleanup: AsyncExitStack, cancel: bool
) -> None:
    image = os.environ.get("SBX_TEST_IMAGE")
    if not image:
        pytest.fail("Set SBX_TEST_IMAGE to the immutable SDK image reference")
    workspaces = a_workspace_manager()
    pool = HabitatPool(
        name="default",
        config=SbxHabitatConfig(image=image),
        nerve=Nerve(),
        workspaces=workspaces,
        volumes=workspaces.volumes,
    )
    scope = InvocationScope(user_id=uuid7(), conversation_id=uuid7())
    sandbox = pool.residence(scope).habitat
    assert isinstance(sandbox, SbxHabitat)
    sbx_cleanup.push_async_callback(remove_sandbox, sandbox)
    sbx_cleanup.push_async_callback(pool.close)
    callbacks = Callbacks()
    async with (
        pool.enter(scope, uuid7(), a_home_volume(pool, scope)),
        NativeAcpClient.connect(
            provider,
            callbacks,
            schema.InitializeRequest(protocol_version=1),
            habitat=sandbox,
            cwd="/home/agent/workspace",
            env={"HOME": "/home/agent"},
        ) as client,
    ):
        session = await client.new_session(
            schema.NewSessionRequest(cwd="/home/agent/workspace", mcp_servers=[])
        )
        async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
            prompt = tasks.create_task(
                request_model(
                    client.connection,
                    "session/prompt",
                    schema.PromptRequest(
                        session_id=session.session_id,
                        prompt=[acp.text_block("hello")],
                    ),
                    schema.PromptResponse,
                )
            )
            await callbacks.asked.wait()
            assert not prompt.done()
            assert callbacks.permissions[0].session_id == session.session_id
            assert callbacks.updates
            if cancel:
                await notify_model(
                    client.connection,
                    "session/cancel",
                    schema.CancelNotification(session_id=session.session_id),
                )
            else:
                callbacks.answered.set()
            assert (await prompt).stop_reason == ("cancelled" if cancel else "end_turn")
    raw = await sandbox.control(
        "exec", sandbox.id, "cat", "/home/agent/acp-requests.jsonl"
    )
    records = [json.loads(line) for line in raw.splitlines()]
    if not cancel:
        reply = next(
            record["message"]
            for record in records
            if record["message"].get("id") == "permission"
        )
        assert reply["result"]["outcome"] == {
            "outcome": "selected",
            "optionId": "yes",
        }
    await sandbox.control(
        "exec",
        sandbox.id,
        "timeout",
        "5",
        "sh",
        "-c",
        'while test -d "/proc/$1"; do sleep 0.05; done',
        "sh",
        str(records[0]["pid"]),
    )
    assert not await cli_pids(sandbox, argument_pattern="octomate-acp-acceptanc[e]")
