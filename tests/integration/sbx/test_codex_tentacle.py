"""Guest Codex reuse with a scripted provider or opt-in authenticated inference."""

import json
import os
from base64 import b64decode
from contextlib import AsyncExitStack
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from shlex import quote

import pytest
from fastapi import UploadFile
from fastmcp.exceptions import ToolError
from httpx2 import URL
from openai_codex import AsyncThread
from openai_codex import CodexConfig as RuntimeConfig
from openai_codex.api import ApprovalMode, Sandbox
from openai_codex.generated.v2_all import (
    FsReadFileResponse,
    McpServerToolCallResponse,
    Thread,
)
from pydantic_ai.messages import ModelRequest, UserPromptPart
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import OctomateConfig
from octomate.config.agents import CodexConfig
from octomate.config.habitat import SbxHabitatConfig
from octomate.habitat.sbx import SbxHabitat
from octomate.managers.gateway import OctomateSession
from octomate.managers.habitat import Invocation
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.habitat import InvocationScope
from octomate.schemas.thread import ThreadKey
from octomate.types.json import JsonObject
from tentacles.codex import CodexTentacle
from tests.integration.native_sandbox.matrix import ToolOutcome
from tests.integration.native_sandbox.provider import (
    ProviderRequest,
    ScriptedProvider,
    local_provider,
)
from tests.integration.sbx import cli_pids, expire_idle, remove_sandbox
from tests.support.invocations import invocation_for
from tests.support.users import a_user, auth_config


@pytest.mark.timeout(600)
@pytest.mark.parametrize(
    "live",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.skipif(
                os.environ.get("SBX_TEST_CODEX_TURN") != "1",
                reason="Set SBX_TEST_CODEX_TURN=1 to use the sbx OpenAI credential",
            ),
        ),
    ],
    ids=["scripted", "authenticated"],
)
async def test_driven_turns_reuse_the_guest_client_and_native_session(
    in_memory_engine: AsyncEngine,
    sbx_cleanup: AsyncExitStack,
    tmp_path: Path,
    live: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    image = os.environ.get("SBX_TEST_IMAGE")
    if not image:
        pytest.fail("Set SBX_TEST_IMAGE to the immutable SDK image reference")
    core_home = tmp_path / "core-codex"
    core_home.mkdir()
    respond = ScriptedProvider.events

    def respond_to_probe(
        provider: ScriptedProvider, request: ProviderRequest
    ) -> list[JsonObject]:
        if "Execute the synthetic probe once." not in request.model_dump_json():
            return respond(replace(provider, outcome=ToolOutcome("done")), request)
        return respond(provider, request)

    monkeypatch.setattr(ScriptedProvider, "events", respond_to_probe)
    state = ScriptedProvider("responses")
    host = Octomate(config=OctomateConfig(auth=auth_config()))
    host.habitats["native"].config = SbxHabitatConfig(image=image)
    owner = await a_user("codex-owner", profiles={"im": "codex-owner"})
    profile = await host.users.profile("im", "codex-owner")
    assert profile is not None
    project = await host.projects.create(owner.id, name="codex-habitat")
    thread = await host.threads.ensure(
        ThreadKey(
            channel_tentacle_id="im",
            chat_type="thread",
            chat_id="codex-owner",
            channel_thread_id="codex-work",
        ),
        project=project,
        owner_id=project.owner_id,
    )
    thread_id = thread.id
    address = ChannelAddress(
        "im",
        "thread",
        "codex-owner",
        user_id="codex-owner",
        channel_thread_id="codex-work",
    )
    sandbox = (
        host.habitats["native"]
        .residence(InvocationScope(user_id=owner.id, conversation_id=uuid7()))
        .habitat
    )
    assert isinstance(sandbox, SbxHabitat)
    sbx_cleanup.push_async_callback(remove_sandbox, sandbox)
    sbx_cleanup.push_async_callback(host.habitats["native"].close)

    async with AsyncExitStack() as resources:
        overrides: tuple[str, ...] = ()
        if not live:
            provider_url = resources.enter_context(local_provider(state))
            guest_url = str(URL(provider_url).copy_with(host="host.docker.internal"))
            overrides = (
                'model_provider="audit"',
                'model="gpt-5"',
                "model_providers.audit="
                + json.dumps(
                    {
                        "name": "audit",
                        "base_url": guest_url + "/v1",
                        "wire_api": "responses",
                        "requires_openai_auth": False,
                    }
                ).replace(": ", " = "),
            )
        runtime = RuntimeConfig(
            env={"CODEX_HOME": str(core_home)},
            config_overrides=overrides,
        )
        tentacle = CodexTentacle(
            host,
            config=CodexConfig(runtime=runtime, permission_mode="user_review"),
            commands=host.commands,
            projects=host.projects,
            threads=host.threads,
            files=host.files,
            conversations=host.conversations,
            deferred_actions=host.deferred_actions,
            workspaces=host.workspaces,
            users=host.users,
            bearers=host.bearers,
            auth=host.auth,
            gateway_manager=host.gateway,
        )
        host.connect(tentacle)
        await resources.enter_async_context(host.lifespan(host))
        await resources.enter_async_context(tentacle)
        conversation = await tentacle.resolve_conversation(
            thread_id, conversation_address=address
        )
        session = OctomateSession(
            nerves=host.nerves,
            channel_routes={},
            current_agent_id=tentacle.id,
            conversation_id=conversation.id,
            user_profile=profile,
            users=host.users,
            threads=host.threads,
            workspaces=host.workspaces,
        )
        host.gateway.register(session)
        resources.callback(host.gateway.unregister, session)
        previous = None
        pids = []
        external_id = None
        memory_token = uuid7().hex
        attachment = await host.files.write(
            UploadFile(BytesIO(b"retained-attachment-proof"), filename="notes.txt"),
            owner_id=owner.id,
        )
        attachment_path = ""
        boot = None
        last_invocation: Invocation | None = None
        ink = tentacle.ink
        for turn, command in enumerate(
            (
                "printf habitat-proof > proof.txt; uname -s",
                "cat proof.txt; uname -s",
                "cat proof.txt; uname -s",
            )
        ):
            state.tool = "exec_command"
            state.call_id = str(uuid7())
            state.outcome = None
            async with (
                invocation_for(
                    tentacle,
                    conversation_address=address,
                    thread_id=thread_id,
                    owner_id=owner.id,
                ) as invocation,
                host.gateway.bind_invocation(invocation),
            ):
                last_invocation = invocation
                prompt = await host.threads.prepare_prompt(
                    "Execute the synthetic probe once.",
                    [attachment.id] if turn == 0 else [],
                    invocation=invocation,
                )
                if turn == 0:
                    assert isinstance(prompt, list)
                    attachment_path = str(prompt[-1]).split(": ", 1)[1]
                command += f"; cat {quote(attachment_path)}"
                state.arguments = {"cmd": command, "max_output_tokens": 1000}
                if boot is not None:
                    assert (
                        await sandbox.control(
                            "exec",
                            sandbox.id,
                            "cat",
                            "/proc/sys/kernel/random/boot_id",
                        )
                        != boot
                    )
                if live:
                    prompt = (
                        f"Remember this token for the next turn: {memory_token}. "
                        if previous is None
                        else "Recall the token I gave you in the previous turn. "
                    ) + (
                        f"Run exactly this shell command: {command!r}. "
                        "Reply with the remembered token and the command output. "
                        "Do not write the token to any file."
                    )
                result = await tentacle.run(
                    prompt,
                    conversation_address=address,
                    invocation=invocation,
                    interactive=False,
                    model=os.environ.get("SBX_TEST_CODEX_MODEL", "gpt-6.2-sol")
                    if live
                    else None,
                )
                if live:
                    assert memory_token in result.output
                    assert "Linux" in result.output
                    assert previous is None or "habitat-proof" in result.output
                    assert json.loads(
                        await sandbox.control(
                            "exec",
                            sandbox.id,
                            "cat",
                            f"{invocation.home}/.codex/auth.json",
                        )
                    ) == {"OPENAI_API_KEY": "proxy-managed"}
                else:
                    assert result.output == "done"
                    assert state.outcome is not None
                    assert "retained-attachment-proof" in state.outcome.text
                    assert "Linux" in state.outcome.text
                    assert previous is None or "habitat-proof" in state.outcome.text
                client = await ink.pool.acquire(invocation.habitat)
                assert client is not await ink.pool.acquire()
                assert client.transport.config.env is not None
                assert client.transport.config.env["CODEX_HOME"] == ""
                assert client.transport.config.env["HOME"] == str(invocation.home)
                current_pids = await cli_pids(sandbox, argument_pattern="app-serve[r]")
                assert len(current_pids) == 1
                conversation = await host.conversations.get(
                    invocation.conversation.id, with_runs=False
                )
                assert conversation.external_id is not None
                expected_provider = "audit"
                if live:
                    mode = await sandbox.control(
                        "exec", sandbox.id, "printenv", "SBX_CRED_OPENAI_MODE"
                    )
                    expected_provider = (
                        "sandboxd" if mode.strip() == b"oauth" else "openai"
                    )
                native_thread = await AsyncThread(
                    client, conversation.external_id
                ).read()
                assert native_thread.thread.model_provider == expected_provider
                if boot is None:
                    assert previous is None or client is previous
                    assert not pids or current_pids == pids
                else:
                    assert client is not previous
                    assert previous is not None
                    assert previous.transport.closing
                assert external_id is None or conversation.external_id == external_id
                previous, pids, external_id = (
                    client,
                    current_pids,
                    conversation.external_id,
                )
                assert (
                    invocation.workspace.path / "proof.txt"
                ).read_text() == "habitat-proof"
                assert "octomate_driven" in await ink.mcp_status(
                    conversation.external_id
                )
                response = await client._client.request(
                    "mcpServer/tool/call",
                    {
                        "threadId": conversation.external_id,
                        "server": "octomate_driven",
                        "tool": "projects_list",
                        "arguments": {},
                    },
                    response_model=McpServerToolCallResponse,
                )
                assert "codex-habitat" in response.model_dump_json()
            with pytest.raises(ToolError, match="No active Octomate invocation"):
                await sandbox.reh.gateways[conversation.id].invoke(
                    "callToolForServer",
                    {"serverId": "octomate", "name": "projects_list", "args": {}},
                )
            assert (
                not host.habitats["native"]
                .residence(
                    InvocationScope(
                        user_id=owner.id, conversation_id=invocation.conversation.id
                    )
                )
                .invocations
            )
            if turn == 1:
                boot = await expire_idle(
                    host.habitats["native"],
                    InvocationScope(
                        user_id=owner.id, conversation_id=invocation.conversation.id
                    ),
                )
        assert not list(core_home.glob("sessions/**/*.jsonl"))
        if not live:
            assert external_id is not None
            assert last_invocation is not None
            assert previous is not None
            invocation = last_invocation
            client = previous
            source = await AsyncThread(client, external_id).read(include_turns=True)
            assert len(source.thread.turns) == 3
            destination = str(invocation.cwd / "fork")
            await sandbox.control("exec", sandbox.id, "mkdir", "-p", destination)
            forked_id = await ink.fork_session(
                external_id,
                cwd=Path(destination),
                habitat=sandbox,
                home=invocation.home,
                env=invocation.habitat.environment,
                last_turn_id=source.thread.turns[0].id,
            )
            forked = AsyncThread(client, forked_id)
            history = await forked.read(include_turns=True)
            assert forked_id != external_id
            assert [turn.id for turn in history.thread.turns] == [
                source.thread.turns[0].id
            ]
            assert history.thread.cwd.root == destination
            state.call_id = str(uuid7())
            state.arguments = {"cmd": "pwd", "max_output_tokens": 1000}
            state.outcome = None
            continued = await forked.run(
                "Execute the synthetic probe once.",
                cwd=destination,
                approval_mode=ApprovalMode.deny_all,
                sandbox=Sandbox.full_access,
            )
            assert continued.final_response == "done"
            assert state.outcome is not None
            assert destination in state.outcome.text
            unchanged = await AsyncThread(client, external_id).read(include_turns=True)
            assert unchanged.thread.turns == source.thread.turns
            assert len((await forked.read(include_turns=True)).thread.turns) == 2
            assert await cli_pids(sandbox, argument_pattern="app-serve[r]") == pids
            await exercise_uploaded_history(tentacle, invocation, source.thread, state)
            assert await cli_pids(sandbox, argument_pattern="app-serve[r]") == pids
            assert not list(core_home.glob("sessions/**/*.jsonl"))
    assert previous is not None
    assert previous.transport.closing
    assert not await cli_pids(sandbox, argument_pattern="app-serve[r]")


async def exercise_uploaded_history(
    tentacle: CodexTentacle,
    invocation: Invocation,
    source: Thread,
    state: ScriptedProvider,
) -> None:
    """Import an upload whose native session ID does not exist in the guest."""
    owner_id = invocation.owner_id
    assert owner_id is not None
    habitat = invocation.habitat
    assert isinstance(habitat, SbxHabitat)
    client = await tentacle.ink.pool.acquire(thread_id=source.id)
    assert source.path is not None
    response = await client._client.request(
        "fs/readFile", {"path": source.path}, response_model=FsReadFileResponse
    )
    opening, remainder = b64decode(response.data_base64).split(b"\n", 1)
    native_id = str(uuid7())
    metadata = json.loads(opening)
    metadata["payload"]["id"] = native_id
    metadata["payload"]["session_id"] = native_id
    uploaded = json.dumps(metadata).encode() + b"\n" + remainder
    completed_id = source.turns[0].id
    end = 0
    for line in uploaded.splitlines(keepends=True):
        end += len(line)
        record = json.loads(line)
        if (
            record["type"] == "event_msg"
            and record["payload"].get("type") == "task_complete"
            and record["payload"].get("turn_id") == completed_id
        ):
            break
    else:
        pytest.fail("Native rollout has no completed first turn")
    native_thread = await tentacle.threads.ensure(
        ThreadKey(
            channel_tentacle_id="codex",
            chat_type="thread",
            chat_id=str(owner_id),
            channel_thread_id=native_id,
        ),
        native=True,
    )
    native = await tentacle.conversations.ensure(
        native_thread.id, agent_tentacle_id=tentacle.id
    )
    await tentacle.conversations.record_external_run(
        native,
        completed_id,
        [ModelRequest(parts=[UserPromptPart("Execute the synthetic probe once.")])],
        native_session_id=native_id,
        model_name="gpt-5",
        permission_mode="full_access",
        end_offset=end,
    )
    await tentacle.conversations.store_transcript(
        UploadFile(BytesIO(uploaded), filename="rollout.jsonl"),
        0,
        conversation=native,
        files=tentacle.files,
        owner_id=owner_id,
    )
    native = await tentacle.conversations.get(native.id)
    address = ChannelAddress(
        "im",
        "thread",
        "codex-owner",
        user_id="codex-owner",
        channel_thread_id="imported",
    )
    target_thread = await tentacle.threads.ensure(
        ThreadKey(
            channel_tentacle_id="im",
            chat_type="thread",
            chat_id="codex-owner",
            channel_thread_id="imported",
        ),
        project=invocation.project,
        owner_id=invocation.owner_id,
    )
    target = await tentacle.conversations.ensure(
        target_thread.id, agent_tentacle_id=tentacle.id
    )
    assert invocation.preferences is not None
    imported = await tentacle.fork_transcript(
        native,
        target,
        owner_id=owner_id,
        cwd=invocation.workspace.path,
        preferences=invocation.preferences,
    )
    assert imported.external_id not in {None, native_id, source.id}
    assert imported.external_id is not None
    history = await AsyncThread(client, imported.external_id).read(include_turns=True)
    assert [turn.id for turn in history.thread.turns] == [completed_id]
    assert history.thread.turns[0].items == source.turns[0].items
    assert imported.transcript_file_id is not None
    assert (
        await tentacle.files.read(imported.transcript_file_id, owner_id=owner_id)
        == uploaded[:end]
    )
    assert native.transcript_file_id is not None
    assert (
        await tentacle.files.read(native.transcript_file_id, owner_id=owner_id)
        == uploaded
    )
    assert target.external_id is None
    state.call_id = str(uuid7())
    state.arguments = {"cmd": "pwd", "max_output_tokens": 1000}
    state.outcome = None
    async with invocation_for(
        tentacle,
        conversation_address=address,
        thread_id=target_thread.id,
        owner_id=owner_id,
    ) as destination:
        result = await tentacle.run(
            "Execute the synthetic probe once.",
            conversation_address=address,
            invocation=destination,
            interactive=False,
        )
        assert result.output == "done"
        assert state.outcome is not None
        assert str(destination.cwd) in state.outcome.text
    resumed = await AsyncThread(client, imported.external_id).read(include_turns=True)
    assert len(resumed.thread.turns) == 2
    assert resumed.thread.turns[0].items == source.turns[0].items
    # A failed import must not leave a private rollout behind in the guest.
    assert invocation.home is not None
    home = invocation.home / ".codex"
    imports = f"{home}/sessions/users/{owner_id.hex}"
    before = await habitat.control("exec", habitat.id, "ls", imports)
    with pytest.raises(RuntimeError, match="abort import"):
        async with tentacle.ink.import_transcript(
            uploaded,
            external_id=native_id,
            owner_id=owner_id,
            habitat=habitat,
            mode=invocation.mode,
            home=invocation.home,
            env=invocation.habitat.environment,
        ):
            raise RuntimeError("abort import")
    assert await habitat.control("exec", habitat.id, "ls", imports) == before
