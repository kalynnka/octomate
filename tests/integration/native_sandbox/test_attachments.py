"""Materialized attachments stay editable through real resident tools and re-entry."""

import json
from contextlib import AsyncExitStack
from io import BytesIO
from pathlib import Path
from shlex import quote
from typing import Literal

import anyio
import pytest
from fastapi import UploadFile
from openai_codex import CodexConfig as RuntimeConfig
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config.agents import ClaudeCodeConfig, CodexConfig
from octomate.schemas.thread import ThreadKey
from octomate.schemas.user import HabitatPreferences
from tentacles.claude import ClaudeTentacle
from tentacles.codex import CodexTentacle
from tests.integration.native_sandbox.matrix import SandboxTree
from tests.integration.native_sandbox.provider import ScriptedProvider, local_provider
from tests.integration.native_sandbox.runners import ADDRESS, deepseek_runner
from tests.support.invocations import invocation_for
from tests.support.managers import a_project, a_registry
from tests.support.users import a_user


@pytest.mark.timeout(180)
@pytest.mark.parametrize("harness", ["codex", "claude"])
@pytest.mark.parametrize("cold", [False, True], ids=["retained", "cold"])
async def test_resident_attachment_edit_and_reentry(
    sandbox_tree: SandboxTree,
    tmp_path: Path,
    in_memory_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    harness: Literal["codex", "claude"],
    cold: bool,
) -> None:
    owner = await a_user("attachment-owner")
    host = Octomate()
    project = a_project(sandbox_tree.workspace, owner_id=owner.id)
    additional_root = sandbox_tree.workspace.parent / "additional"
    additional_root.mkdir()
    additional = a_project(additional_root, name="additional", owner_id=owner.id)
    host.workspaces.projects = await a_registry(project, additional)
    host.volumes.host_storage.root = sandbox_tree.workspace.parent / "volumes"
    thread = await host.threads.ensure(
        ThreadKey.model_validate(ADDRESS),
        project=project,
        additional_projects=[additional],
        owner_id=owner.id,
    )
    stored = await host.files.write(
        UploadFile(BytesIO(b"retained-attachment-proof"), filename="notes.txt"),
        owner_id=owner.id,
    )
    state = ScriptedProvider(
        "responses" if harness == "codex" else "anthropic",
        prompt="Execute the synthetic probe once.",
    )
    async with AsyncExitStack() as resources:
        url = resources.enter_context(local_provider(state))
        home = tmp_path / harness
        home.mkdir()
        if harness == "codex":
            runtime = RuntimeConfig(
                env={"CODEX_HOME": str(home), "HOME": str(home), "OPENAI_API_KEY": ""},
                config_overrides=(
                    'model_provider="audit"',
                    'model="gpt-6-luna"',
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
            await resources.enter_async_context(tentacle)
        else:
            monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
            monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-provider-key")
            monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
            monkeypatch.setenv("ANTHROPIC_BASE_URL", url)
            monkeypatch.setenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
            tentacle = ClaudeTentacle(
                host,
                auth=host.auth,
                config=ClaudeCodeConfig(permission_mode="acceptEdits"),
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
            resources.push_async_callback(tentacle.session_tailer.shutdown)
            resources.push_async_callback(tentacle.ink.close)
        resources.push_async_callback(host.habitats["native"].close)
        path = ""
        foreign = sandbox_tree.outside / "secret.txt"
        session_id = None
        for turn in range(7):
            state.call_id = str(uuid7())
            state.outcome = None
            async with invocation_for(
                tentacle,
                conversation_address=ADDRESS,
                thread_id=thread.id,
                owner_id=owner.id,
            ) as invocation:
                prompt = await host.threads.prepare_prompt(
                    "Execute the synthetic probe once.",
                    [stored.id] if turn == 0 else [],
                    invocation=invocation,
                )
                if turn == 0:
                    assert isinstance(prompt, list)
                    path = str(prompt[-1]).split(": ", 1)[1]
                    (Path(invocation.cwd) / "attachment-link").symlink_to(path)
                    foreign = Path(path).parents[1].parent / str(uuid7()) / "secret.txt"
                    foreign.parent.mkdir()
                    foreign.write_text("other-thread-secret")
                target = path if turn < 2 else str(invocation.cwd / "attachment-link")
                if turn == 3:
                    target = str(foreign)
                if turn == 4:
                    target = str(invocation.cwd / "project-write.txt")
                if turn in {5, 6}:
                    target = str(invocation.additional_dirs[0] / "additional-write.txt")
                write = turn in {1, 4, 5}
                state.tool = "exec_command" if harness == "codex" else "Read"
                state.arguments = (
                    {
                        "cmd": f"printf changed > {quote(target)}"
                        if write
                        else f"cat {quote(target)}",
                        "max_output_tokens": 1000,
                    }
                    if harness == "codex"
                    else {"file_path": target}
                )
                if harness == "claude" and write:
                    state.tool = "Write"
                    state.arguments["content"] = "changed"
                if harness == "codex" and turn == 0:
                    await host.conversations.set_name(
                        invocation.conversation, "Attachment test"
                    )
                await tentacle.run(
                    prompt,
                    conversation_address=ADDRESS,
                    invocation=invocation,
                    interactive=False,
                    model="claude-sonnet-4-6" if harness == "claude" else None,
                )
                assert state.outcome is not None
                if turn == 0:
                    assert "retained-attachment-proof" in state.outcome.text, (
                        state.outcome
                    )
                elif turn in {1, 4, 5}:
                    assert await anyio.Path(target).read_text() == "changed", (
                        state.outcome
                    )
                elif turn == 3:
                    assert "other-thread-secret" not in state.outcome.text, (
                        state.outcome
                    )
                else:
                    assert "changed" in state.outcome.text, state.outcome
                conversation = await host.conversations.get(invocation.conversation.id)
                assert conversation.external_id is not None
                assert session_id is None or conversation.external_id == session_id
                session_id = conversation.external_id
            if turn == 1 and cold:
                if isinstance(tentacle, CodexTentacle):
                    client = await tentacle.ink.pool.acquire(thread_id=session_id)
                    await client.__aexit__(None, None, None)
                else:
                    await tentacle.ink.close()
        assert await anyio.Path(path).read_bytes() == b"changed"
        assert (
            await host.files.read(stored.id, owner_id=owner.id)
            == b"retained-attachment-proof"
        )


@pytest.mark.timeout(180)
async def test_deepseek_attachment_file_read_after_reentry(
    sandbox_tree: SandboxTree,
    tmp_path: Path,
    in_memory_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = await a_user("attachment-owner")
    host = Octomate()
    project = a_project(sandbox_tree.workspace, owner_id=owner.id)
    extra = sandbox_tree.workspace.parent / "additional"
    extra.mkdir()
    additional = a_project(extra, owner_id=owner.id)
    host.workspaces.projects = await a_registry(project, additional)
    host.volumes.host_storage.root = sandbox_tree.workspace.parent / "volumes"
    thread = await host.threads.ensure(
        ThreadKey.model_validate(ADDRESS),
        project=project,
        additional_projects=[additional],
        owner_id=owner.id,
    )
    stored = await host.files.write(
        UploadFile(BytesIO(b"retained-attachment-proof"), filename="notes.txt"),
        owner_id=owner.id,
    )
    conversation = await host.conversations.ensure(
        thread.id, agent_tentacle_id="deepseek"
    )
    try:
        async with host.habitats["native"].invoke(
            preferences={"habitat": HabitatPreferences(name="native", mode="native")},
            thread=thread,
            conversation=conversation,
            owner_id=owner.id,
        ) as invocation:
            prompt = await host.threads.prepare_prompt(
                "Read the attachment",
                [stored.id],
                invocation=invocation,
            )
            assert isinstance(prompt, list)
            path = str(prompt[-1]).split(": ", 1)[1]
        async with deepseek_runner(
            host, thread.id, tmp_path, monkeypatch, owner_id=owner.id
        ) as call:
            await call("shell", "printf extra-proof > ../additional/proof.txt")
            assert (extra / "proof.txt").read_text() == "extra-proof"
            for _ in range(2):
                outcome = await call("file", path)
                assert "retained-attachment-proof" in outcome.text, outcome
    finally:
        await host.habitats["native"].close()
