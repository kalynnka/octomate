"""Opt-in model calls through the core SDK and an actual guest Claude CLI."""

import asyncio
import json
import os
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack
from dataclasses import replace

import pytest
from claude_agent_sdk import (
    ClaudeAgentOptions,
    ClaudeSDKClient,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    ToolPermissionContext,
)
from pydantic_ai.messages import PartDeltaEvent
from uuid_utils.compat import uuid7

from octomate.config.habitat import SbxHabitatConfig
from octomate.habitat.sbx import SbxHabitat
from octomate.managers.habitat import HabitatPool
from octomate.nerve import Nerve
from octomate.schemas.habitat import InvocationScope
from octomate.types.json import JsonObject
from tentacles.claude.adapter import ClaudeRunAccumulator
from tentacles.claude.transport import HabitatTransport
from tests.integration.sbx import a_home_volume, cli_pids, remove_sandbox
from tests.support.managers import a_workspace_manager

pytestmark = [
    pytest.mark.timeout(600),
    pytest.mark.skipif(
        os.environ.get("SBX_TEST_CLAUDE_TURN") != "1",
        reason="Set SBX_TEST_CLAUDE_TURN=1 to use the sbx Claude credential for model calls",
    ),
]


@pytest.fixture
async def guest(
    sbx_cleanup: AsyncExitStack,
) -> AsyncGenerator[tuple[HabitatPool, InvocationScope, SbxHabitat]]:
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
    assert (
        sandbox.id
        not in (await sandbox.control("ls", quiet=True)).decode().splitlines()
    )
    try:
        async with pool.enter(scope, uuid7(), a_home_volume(pool, scope)):
            home = sandbox.mounts["home"]
            assert home is not None
            credential = json.loads(
                (
                    await sandbox.control(
                        "exec",
                        sandbox.id,
                        "cat",
                        str(home / ".claude" / ".credentials.json"),
                    )
                ).decode()
            )["claudeAiOauth"]
            if (
                credential["accessToken"] != "sk-ant-oat01-proxy-managed"
                or credential["refreshToken"] != "sk-ant-ort01-proxy-managed"
            ):
                pytest.fail("Sandbox OAuth tokens must be proxy-managed placeholders")
        yield pool, scope, sandbox
    finally:
        for state in pool.residences.values():
            backend = state.habitat
            if isinstance(backend, SbxHabitat) and backend.managed:
                sbx_cleanup.push_async_callback(remove_sandbox, backend)
        sbx_cleanup.push_async_callback(pool.close)


async def turn(client: ClaudeSDKClient, prompt: str) -> ClaudeRunAccumulator:
    accumulator = ClaudeRunAccumulator()
    accumulator.begin(prompt)
    streamed = False
    terminal: ResultMessage | None = None
    await client.query(prompt)
    async for message in client.receive_response():
        for event in accumulator.consume(message):
            streamed |= isinstance(event, PartDeltaEvent)
        if isinstance(message, ResultMessage):
            terminal = message
    assert terminal is not None, "Claude ended without a result"
    assert not terminal.is_error, terminal.result
    assert streamed, "No native stream events were translated in core"
    return accumulator


async def test_model_tools_resume_interrupt_and_cancel(
    guest: tuple[HabitatPool, InvocationScope, SbxHabitat],
) -> None:
    pool, scope, sandbox = guest
    token = uuid7().hex
    command = f"printf '%s' '{token}' > transport-proof.txt"
    asked, answer = asyncio.Event(), asyncio.Event()
    approvals: list[str] = []

    async def approve(
        tool: str,
        arguments: JsonObject,
        context: ToolPermissionContext,
    ) -> PermissionResultAllow | PermissionResultDeny:
        if tool != "Bash" or arguments.get("command") != command:
            return PermissionResultDeny(
                message=f"Use exactly this Bash command: {command}"
            )
        assert context.tool_use_id
        approvals.append(command)
        asked.set()
        await answer.wait()
        return PermissionResultAllow(updated_input=arguments)

    options = ClaudeAgentOptions(
        cli_path="/usr/local/bin/claude",
        cwd="/home/agent/workspace",
        model=os.environ.get("SBX_TEST_CLAUDE_MODEL", "haiku"),
        tools=["Bash"],
        can_use_tool=approve,
        permission_mode="default",
        setting_sources=[],
        strict_mcp_config=True,
        include_partial_messages=True,
        max_turns=4,
        max_budget_usd=0.5,
        session_id=str(uuid7()),
        # The kit keeps the credential in the owner's home volume.
        env={"CLAUDE_CONFIG_DIR": f"{sandbox.mounts['home']}/.claude"},
    )
    prompt = f"Use Bash to run exactly: {command}\nThen reply with the token you wrote."
    async with (
        pool.enter(scope, uuid7(), a_home_volume(pool, scope)),
        HabitatTransport.client(sandbox, options) as client,
    ):
        async with asyncio.TaskGroup() as tasks:
            response = tasks.create_task(turn(client, prompt))
            async with asyncio.timeout(120):
                await asked.wait()
            await sandbox.control(
                "exec",
                sandbox.id,
                "test",
                "!",
                "-e",
                "/home/agent/workspace/transport-proof.txt",
            )
            await client.set_permission_mode("default")
            answer.set()
        assert token in response.result().result_text
        assert response.result().session_id == options.session_id
        assert approvals == [command]
        assert (
            await sandbox.control(
                "exec",
                sandbox.id,
                "cat",
                "/home/agent/workspace/transport-proof.txt",
            )
            == token.encode()
        )
    assert not pool.residence(scope).invocations
    assert await cli_pids(sandbox) == []

    resumed = replace(options, session_id=None, resume=options.session_id, tools=[])
    async with (
        pool.enter(scope, uuid7(), a_home_volume(pool, scope)),
        HabitatTransport.client(sandbox, resumed) as client,
    ):
        result = await turn(
            client,
            "What token did you write in the previous turn? Reply with only that token; do not use tools.",
        )
        assert token in result.result_text
        assert result.session_id == options.session_id

    interrupt = asyncio.Event()

    async def pending(fresh: ClaudeAgentOptions) -> None:
        async with (
            pool.enter(scope, uuid7(), a_home_volume(pool, scope)),
            HabitatTransport.client(sandbox, fresh) as client,
        ):
            await client.query(prompt)
            await interrupt.wait()
            await client.interrupt()
            results = [
                message
                async for message in client.receive_response()
                if isinstance(message, ResultMessage)
            ]
            assert results, "Interrupt did not finish the turn"

    for cancel in (False, True):
        asked.clear()
        answer.clear()
        interrupt.clear()
        fresh = replace(options, session_id=str(uuid7()))

        async with asyncio.TaskGroup() as tasks:
            pending_turn = tasks.create_task(pending(fresh))
            async with asyncio.timeout(120):
                await asked.wait()
            assert await cli_pids(sandbox), "Expected a live guest CLI"
            if cancel:
                pending_turn.cancel()
            else:
                interrupt.set()
        assert pending_turn.cancelled() is cancel
        assert not pool.residence(scope).invocations
        assert await cli_pids(sandbox) == []
