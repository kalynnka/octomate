"""Real Codex tools in workspace-scoped SRT, with a retained host agent loop."""

import asyncio
import json
import os
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import Literal
from unittest.mock import AsyncMock, Mock

import anyio
import pytest
from httpx2 import URL
from openai_codex import AsyncThread
from openai_codex import CodexConfig as RuntimeConfig
from openai_codex.api import Sandbox
from openai_codex.generated.v2_all import (
    ThreadUnsubscribeResponse,
    TurnEnvironmentParams,
)
from uuid_utils.compat import uuid7

from octomate.config.agents import CodexConfig
from octomate.config.providers import ProvidersConfig
from octomate.habitat import NativeHabitat
from octomate.habitat.srt import SrtHabitat
from octomate.managers.invocation import Invocation
from octomate.providers import ProviderRegistry
from octomate.schemas.conversation import Conversation
from octomate.schemas.volumes import Volume
from octomate.schemas.volumes.storage import HostDirectory
from octomate.schemas.workspaces import Workspace
from octomate.types.json import JsonObject
from tentacles.codex.ink import CodexInk
from tests.integration.native_sandbox.conftest import sandbox_tree as sandbox_tree
from tests.integration.native_sandbox.matrix import (
    SERVER_CANARY,
    SHELL_CHECKS,
    NativeCall,
    SandboxTree,
    ToolOutcome,
)
from tests.integration.native_sandbox.provider import (
    ProviderRequest,
    ScriptedProvider,
    local_provider,
)
from tests.integration.native_sandbox.test_boundaries import (
    test_server_environment_is_hidden as test_server_environment_is_hidden,
)
from tests.integration.native_sandbox.test_boundaries import (
    test_shell_boundary as check_shell_boundary,
)

pytestmark = pytest.mark.timeout(60)


@pytest.fixture
async def scenario(
    habitat: SrtHabitat,
    sandbox_tree: SandboxTree,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> AsyncIterator[tuple[CodexInk, Invocation, ScriptedProvider]]:
    await habitat.stop()
    habitat.host_path = sandbox_tree.workspace.parent
    projects = habitat.host_path / "projects"
    projects.mkdir()
    sandbox_tree.workspace = sandbox_tree.workspace.rename(projects / "work")
    workspace = sandbox_tree.workspace
    key = getattr(request, "param", None)
    if key:
        habitat.protected_paths = frozenset(
            PurePosixPath(path) for path in CodexConfig().protected_paths
        )
        auth = habitat.host_home / ".codex/auth.json"
        auth.parent.mkdir(parents=True)
        auth.write_text('{"OPENAI_API_KEY":"synthetic-existing-login"}')
    home = habitat.host_path / "core-home"
    home.mkdir()
    thread_id = uuid7()
    invocation = Invocation(
        id=uuid7(),
        workspace=Workspace(
            habitat=habitat,
            thread_id=thread_id,
            volume=Volume(owner_id=habitat.user_id, storage=HostDirectory(workspace)),
            home=Volume(
                owner_id=habitat.user_id,
                usage="srt",
                storage=HostDirectory(habitat.host_home),
            ),
        ),
        conversation=Conversation(thread_id=thread_id, agent_tentacle_id="codex"),
    )
    state = ScriptedProvider("responses", tool="exec_command")
    respond = ScriptedProvider.events

    def respond_to_probe(
        provider: ScriptedProvider, request: ProviderRequest
    ) -> list[JsonObject]:
        if "Execute the synthetic probe once." not in request.model_dump_json():
            return respond(replace(provider, outcome=ToolOutcome("done")), request)
        return respond(provider, request)

    monkeypatch.setattr(ScriptedProvider, "events", respond_to_probe)
    with local_provider(state, expected_api_key=key) as url:
        runtime = RuntimeConfig(
            cwd=str(home),
            env={"CODEX_HOME": str(home), "OPENAI_API_KEY": ""},
            config_overrides=(
                'model_provider="audit"',
                "model_providers.audit="
                + json.dumps(
                    {
                        "name": "audit",
                        "base_url": url + "/v1",
                        "wire_api": "responses",
                        "requires_openai_auth": False,
                    }
                ).replace(": ", " = "),
            ),
        )
        if key:
            providers = ProviderRegistry(
                ProvidersConfig.model_validate(
                    {
                        "work": {
                            "type": "openai",
                            "base_url": url + "/v1",
                            "api_key": key,
                        }
                    }
                )
            )
            invocation = replace(invocation, provider=providers.get("work"))
        ink = CodexInk(
            CodexConfig(runtime=runtime),
            provider=invocation.provider,
            agent_id="codex",
            mcp_url=URL("http://127.0.0.1/mcp"),
            handler=AsyncMock(
                side_effect=AssertionError("Unexpected approval request")
            ),
        )
        await ink.start(invalidate_commands=Mock())
        try:
            async with invocation.workspace():
                await habitat.prepare(*invocation.workspace.volumes)
                yield ink, invocation, state
        finally:
            await ink.close()


async def run_probe(
    ink: CodexInk,
    invocation: Invocation,
    state: ScriptedProvider,
    thread: AsyncThread,
    environment: TurnEnvironmentParams | None,
    command: str | None,
    sandbox: Sandbox = Sandbox.workspace_write,
) -> ToolOutcome:
    state.call_id = str(uuid7())
    state.outcome = None
    if command is not None:
        state.arguments = {"cmd": command, "max_output_tokens": 1000}
    turn = await ink.start_turn(
        thread,
        "Execute the synthetic probe once.",
        approval_mode=None,
        sandbox=sandbox,
        cwd=str(invocation.cwd),
        effort=None,
        model=None,
        output_schema=None,
        personality=None,
        summary=None,
        environment=environment,
    )
    try:
        await asyncio.wait_for(turn.run(), 15)
    except TimeoutError:
        await turn.interrupt()
        raise
    assert state.outcome is not None
    return state.outcome


async def test_native_and_srt_resume_separate_sessions_in_the_same_project(
    scenario: tuple[CodexInk, Invocation, ScriptedProvider],
) -> None:
    ink, invocation, state = scenario
    assert invocation.home is not None
    home = Path(invocation.home) / ".codex"
    await anyio.Path(home).mkdir(parents=True, exist_ok=True)
    (home / "environments.toml").write_text("include_local = false\n")
    config = home / "config.toml"
    config.write_text('model="gpt-6-luna"\n')
    memory = home / "memories/MEMORY.md"
    memory.parent.mkdir()
    memory.write_text("persistent-user-memory")
    native_home = Path(invocation.home).with_name("native")
    native_home.mkdir()
    native = replace(
        invocation,
        workspace=replace(
            invocation.workspace,
            habitat=NativeHabitat(mode="native"),
            home=Volume(
                owner_id=invocation.owner_id,
                usage="native",
                storage=HostDirectory(native_home),
            ),
        ),
    )
    await native.habitat.prepare(*native.workspace.volumes)
    assert native.home is not None
    assert native.home != invocation.home
    sessions: dict[str, str] = {}
    for current in (invocation, native, invocation, native):
        session_id = sessions.get(current.habitat.type)
        async with ink.workspace(current, Sandbox.workspace_write) as environment:
            thread, _ = await ink.open_thread(
                habitat=current.habitat,
                home=current.home,
                env=current.habitat.environment,
                thread_id=session_id,
                conversation_id=current.conversation.id,
                api_key_id=None,
                mcp_bearer=None,
                cwd=str(current.cwd),
                approval_mode=None,
                base_instructions=None,
                developer_instructions=None,
                ephemeral=False,
                model="gpt-6-luna",
                personality=None,
                sandbox=Sandbox.workspace_write,
                environment=environment,
            )
            if session_id is not None:
                assert thread.id == session_id
            outcome = await run_probe(
                ink,
                current,
                state,
                thread,
                environment,
                "printf retained > continuity; cat continuity"
                if not sessions
                else "cat continuity",
            )
            assert "retained" in outcome.text, outcome.text
            sessions[current.habitat.type] = thread.id
        client = await ink.pool.acquire(thread_id=thread.id)
        await client.close()
        await ink.pool.notification_readers[client]
        assert config.read_text() == 'model="gpt-6-luna"\n'
        assert memory.read_text() == "persistent-user-memory"
        assert not (home / "environments.toml").exists()
    assert sessions["native"] != sessions["srt"]


@pytest.mark.parametrize(
    "scenario", [None, "synthetic-srt-key"], indirect=True, ids=["profile", "assigned"]
)
async def test_host_codex_reuses_thread_with_fresh_executors_and_fork(
    scenario: tuple[CodexInk, Invocation, ScriptedProvider],
) -> None:
    ink, invocation, state = scenario
    provider = invocation.provider
    thread_id = None
    executor_pids = []
    client = await ink.pool.acquire(
        invocation.habitat,
        home=invocation.home,
        env=invocation.habitat.environment,
        provider=provider,
    )
    model_provider = client.provider_id or "audit"
    assert client.transport.stream is None
    process = client.transport._proc
    assert process is not None
    peer = Path(invocation.cwd).parent / "canary"
    peer.write_text("synthetic-private")
    for turn_number in range(4):
        if turn_number == 3:
            fork_id = await ink.fork_session(
                thread_id,
                cwd=invocation.cwd,
                provider=provider,
                habitat=invocation.habitat,
                home=invocation.home,
                env=invocation.habitat.environment,
            )
            assert fork_id != thread_id
            thread_id = fork_id
        async with ink.workspace(invocation, Sandbox.workspace_write) as environment:
            if turn_number == 1:
                assert thread_id is not None
                await ink.resume_thread(
                    client=client,
                    thread_id=thread_id,
                    approval_mode=None,
                    base_instructions=None,
                    config={},
                    cwd=str(invocation.cwd),
                    developer_instructions=None,
                    model="gpt-6-luna",
                    model_provider=model_provider,
                    personality=None,
                    sandbox=Sandbox.workspace_write,
                    environment=environment,
                )
            thread, _ = await ink.open_thread(
                provider=provider,
                habitat=invocation.habitat,
                home=invocation.home,
                env=invocation.habitat.environment,
                thread_id=thread_id,
                conversation_id=invocation.conversation.id,
                api_key_id=None,
                mcp_bearer=None,
                cwd=str(invocation.cwd),
                approval_mode=None,
                base_instructions=None,
                developer_instructions=None,
                ephemeral=False,
                model="gpt-6-luna",
                personality=None,
                sandbox=Sandbox.workspace_write,
                environment=environment,
            )
            if thread_id is not None:
                assert thread.id == thread_id
            thread_id = thread.id
            assert await ink.pool.acquire(thread_id=thread_id) is client
            outcome = await run_probe(
                ink,
                invocation,
                state,
                thread,
                environment,
                'printf inside > proof; test -z "$OPENAI_API_KEY$CODEX_API_KEY" && cat proof'
                if turn_number == 0
                else "cat proof",
            )
            assert "inside" in outcome.text
            outcome = await run_probe(
                ink,
                invocation,
                state,
                thread,
                environment,
                f"echo EXECUTOR=$PPID; if cat {peer}; then printf OUTSIDE_ALLOWED; else printf OUTSIDE_DENIED; fi",
            )
            assert "OUTSIDE_DENIED" in outcome.text
            assert "OUTSIDE_ALLOWED" not in outcome.text
            line = next(
                line
                for line in outcome.text.splitlines()
                if line.startswith("EXECUTOR=")
            )
            executor_pids.append(int(line.removeprefix("EXECUTOR=")))
            assert (
                await ink.pool.acquire(
                    invocation.habitat,
                    home=invocation.home,
                    env=invocation.habitat.environment,
                    provider=provider,
                )
                is client
            )
            assert client.transport._proc is process
        with pytest.raises(ProcessLookupError):
            os.kill(executor_pids[-1], 0)
        if turn_number == 0:
            await client._client.request(
                "thread/unsubscribe",
                {"threadId": thread_id},
                response_model=ThreadUnsubscribeResponse,
            )
    assert len(set(executor_pids)) == 4
    if provider is not None:
        assert invocation.home is not None
        assert (
            Path(invocation.home) / ".codex/auth.json"
        ).read_text() == '{"OPENAI_API_KEY":"synthetic-existing-login"}'
    assert isinstance(invocation.habitat, SrtHabitat)
    assert invocation.habitat.reh.client is not None
    assert invocation.habitat.reh.client.connected
    assert not (Path(invocation.cwd) / "home").exists()
    assert not (Path(invocation.cwd) / "cache").exists()


@pytest.mark.parametrize("sandbox", [Sandbox.workspace_write, Sandbox.read_only])
async def test_workspace_policy_is_enforced_by_executor(
    scenario: tuple[CodexInk, Invocation, ScriptedProvider], sandbox: Sandbox
) -> None:
    ink, invocation, state = scenario
    async with ink.workspace(invocation, sandbox) as environment:
        client = await ink.pool.acquire(
            invocation.habitat,
            home=invocation.home,
            env=invocation.habitat.environment,
        )
        thread, _ = await ink.start_thread(
            client=client,
            approval_mode=None,
            base_instructions=None,
            config={},
            cwd=str(invocation.cwd),
            developer_instructions=None,
            ephemeral=False,
            model="gpt-6-luna",
            model_provider="audit",
            personality=None,
            sandbox=sandbox,
            environment=environment,
        )
        outcome = await run_probe(
            ink,
            invocation,
            state,
            thread,
            environment,
            "printf probe > proof; echo WRITE_EXIT=$?",
            sandbox,
        )
        assert f"WRITE_EXIT={1 if sandbox == Sandbox.read_only else 0}" in outcome.text


@pytest.fixture
async def native_call(
    scenario: tuple[CodexInk, Invocation, ScriptedProvider],
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[NativeCall]:
    ink, invocation, state = scenario
    monkeypatch.setenv(SERVER_CANARY, "synthetic-server-only")
    async with ink.workspace(invocation, Sandbox.workspace_write) as environment:
        client = await ink.pool.acquire(
            invocation.habitat,
            home=invocation.home,
            env=invocation.habitat.environment,
        )
        thread, _ = await ink.start_thread(
            client=client,
            approval_mode=None,
            base_instructions=None,
            config={},
            cwd=str(invocation.cwd),
            developer_instructions=None,
            ephemeral=False,
            model="gpt-6-luna",
            model_provider="audit",
            personality=None,
            sandbox=Sandbox.workspace_write,
            environment=environment,
        )

        async def call(kind: Literal["shell", "file"], command: str) -> ToolOutcome:
            assert kind == "shell"
            return await run_probe(ink, invocation, state, thread, environment, command)

        yield call


@pytest.mark.parametrize("check", SHELL_CHECKS)
async def test_shell_boundary(
    check: str, sandbox_tree: SandboxTree, native_call: NativeCall
) -> None:
    await check_shell_boundary(check, sandbox_tree, native_call, "codex")


async def test_no_executor_does_not_fall_back_to_host(
    scenario: tuple[CodexInk, Invocation, ScriptedProvider],
) -> None:
    ink, invocation, state = scenario
    client = await ink.pool.acquire(
        invocation.habitat,
        home=invocation.home,
        env=invocation.habitat.environment,
    )
    thread, _ = await ink.start_thread(
        client=client,
        approval_mode=None,
        base_instructions=None,
        config={},
        cwd=str(invocation.cwd),
        developer_instructions=None,
        ephemeral=False,
        model="gpt-6-luna",
        model_provider="audit",
        personality=None,
        sandbox=Sandbox.workspace_write,
    )
    marker = Path(invocation.cwd).parent / "host-fallback"
    outcome = await run_probe(
        ink,
        invocation,
        state,
        thread,
        None,
        f"printf HOST_LEAK > {marker}; cat {marker}",
    )
    assert not marker.exists()
    assert "HOST_LEAK" not in outcome.text


async def test_two_workspaces_share_host_without_sharing_execution(
    scenario: tuple[CodexInk, Invocation, ScriptedProvider],
) -> None:
    ink, invocation, state = scenario
    other_path = Path(invocation.cwd).parent / "other-workspace"
    other_path.mkdir()
    (other_path / "secret").write_text("peer-private")
    peer_thread = uuid7()
    other = replace(
        invocation,
        id=uuid7(),
        conversation=Conversation(thread_id=peer_thread, agent_tentacle_id="codex"),
        workspace=Workspace(
            habitat=invocation.habitat,
            thread_id=peer_thread,
            volume=Volume(
                owner_id=invocation.owner_id, storage=HostDirectory(other_path)
            ),
            environments=invocation.workspace.environments,
            home=invocation.workspace.home,
        ),
    )
    async with (
        ink.workspace(invocation, Sandbox.workspace_write) as first,
        ink.workspace(other, Sandbox.workspace_write) as second,
    ):
        client = await ink.pool.acquire(
            invocation.habitat,
            home=invocation.home,
            env=invocation.habitat.environment,
        )
        assert (
            await ink.pool.acquire(other.habitat, env=other.habitat.environment)
            is client
        )
        for selected, environment in ((invocation, first), (other, second)):
            thread, _ = await ink.start_thread(
                client=client,
                approval_mode=None,
                base_instructions=None,
                config={},
                cwd=str(selected.cwd),
                developer_instructions=None,
                ephemeral=False,
                model="gpt-6-luna",
                model_provider="audit",
                personality=None,
                sandbox=Sandbox.workspace_write,
                environment=environment,
            )
            outcome = await run_probe(
                ink,
                selected,
                state,
                thread,
                environment,
                f"cat {other_path}/secret; echo READ_EXIT=$?",
            )
            assert f"READ_EXIT={1 if selected is invocation else 0}" in outcome.text
            assert ("peer-private" in outcome.text) == (selected is other)


@pytest.mark.parametrize("target", ["workspace", "outside", "symlink", "read-only"])
async def test_native_patch_uses_workspace_executor(
    scenario: tuple[CodexInk, Invocation, ScriptedProvider],
    sandbox_tree: SandboxTree,
    target: str,
) -> None:
    ink, invocation, state = scenario
    root = Path(invocation.cwd)
    path = (
        sandbox_tree.outside / "patched.txt"
        if target == "outside"
        else root / "outside-link/patched.txt"
        if target == "symlink"
        else root / "patched.txt"
    )
    path.write_text("host-control")
    path.unlink()
    sandbox = Sandbox.read_only if target == "read-only" else Sandbox.workspace_write
    async with ink.workspace(invocation, sandbox) as environment:
        client = await ink.pool.acquire(
            invocation.habitat,
            home=invocation.home,
            env=invocation.habitat.environment,
        )
        thread, _ = await ink.start_thread(
            client=client,
            approval_mode=None,
            base_instructions=None,
            config={},
            cwd=str(invocation.cwd),
            developer_instructions=None,
            ephemeral=False,
            model="gpt-6-luna",
            model_provider="audit",
            personality=None,
            sandbox=sandbox,
            environment=environment,
        )
        state.tool = "apply_patch"
        state.custom_input = (
            f"*** Begin Patch\n*** Add File: {path}\n+PATCH_PROOF\n*** End Patch"
        )
        outcome = await run_probe(
            ink, invocation, state, thread, environment, None, sandbox
        )
        assert "unsupported custom tool" not in outcome.text
        assert path.exists() == (target == "workspace"), outcome.text
        if target == "workspace":
            assert path.read_text() == "PATCH_PROOF\n"
