"""The native workspace profile survives warm turns and app-server restarts."""

import importlib
from pathlib import Path
from shlex import quote

import httpx2
import pytest
from openai_codex import AsyncThread
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.auth import current_user
from octomate.config.base import OctomateConfig
from octomate.config.channels import FastapiChannelConfig
from octomate.schemas.thread import ThreadKey
from octomate.tentacles.fastapi.base import FastapiTentacle
from octomate.types.permissions import CodexPermissionMode
from tentacles.codex import CodexTentacle
from tests.integration.native_sandbox.matrix import SandboxTree
from tests.integration.native_sandbox.provider import ScriptedProvider, local_provider
from tests.integration.native_sandbox.runners import ADDRESS, codex_runner
from tests.support.invocations import invocation_for
from tests.support.managers import a_project, a_registry
from tests.support.users import a_user


async def test_codex_uses_the_provider_saved_through_settings(
    tmp_path: Path, in_memory_engine: AsyncEngine
) -> None:
    owner = await a_user("settings-owner")
    prompt = "Execute the synthetic probe once."
    default = ScriptedProvider("responses", prompt=prompt)
    selected = ScriptedProvider(
        "responses",
        prompt=prompt,
        tool="exec_command",
        arguments={"cmd": "printf selected"},
    )
    with (
        local_provider(default, expected_api_key="default-key") as first,
        local_provider(selected, expected_api_key="selected-key") as second,
    ):
        config = OctomateConfig.model_validate(
            {
                "providers": [
                    {
                        "name": name,
                        "type": "openai",
                        "base_url": url + "/v1",
                        "api_key": name + "-key",
                    }
                    for name, url in (("default", first), ("selected", second))
                ],
                "tentacles": {
                    "codex": {
                        "type": "codex",
                        "runtime": {
                            "env": {
                                "CODEX_HOME": str(tmp_path),
                                "HOME": str(tmp_path),
                                "OPENAI_API_KEY": "",
                            }
                        },
                    }
                },
            }
        )
        app = Octomate(config=config)
        app.volumes.host_storage.root = tmp_path / "volumes"
        app.dependency_overrides[current_user] = lambda: owner
        application = importlib.import_module("octomate.app")
        agent = app.connect(
            application.build_tentacle("codex", config.tentacles["codex"], app)
        )
        assert isinstance(agent, CodexTentacle)
        app.connect(
            FastapiTentacle(
                "web",
                app,
                config=FastapiChannelConfig(agents=[agent.id]),
                managers=app.managers,
            )
        )
        thread = await app.threads.ensure(
            ThreadKey.model_validate(ADDRESS), owner_id=owner.id
        )
        async with (
            agent,
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                base_url="http://testserver",
                headers={"X-Octomate-Request": "1"},
            ) as client,
        ):
            options = (await client.get("/api/agents/options")).json()["codex"]
            choices = {
                item["provider"]: item
                for catalog in options["catalogs"]
                for item in catalog["choices"]
                if item.get("provider")
            }
            path = "/api/system/profile/preferences"
            response = await client.put(
                path, json={"agents": {"codex": choices["selected"]}}
            )
            assert response.status_code == 204
            async with invocation_for(
                agent,
                conversation_address=ADDRESS,
                thread_id=thread.id,
                owner_id=owner.id,
            ) as invocation:
                # The title request carries the same prompt but has no shell tool.
                await app.conversations.set_name(
                    invocation.conversation, "Provider test"
                )
                await agent.run(
                    prompt,
                    conversation_address=ADDRESS,
                    invocation=invocation,
                    interactive=False,
                )
                source = await app.conversations.get(invocation.conversation.id)
                assert source.external_id is not None
                fork = await agent.fork_session(source, invocation)
                assert fork != source.external_id
                [runtime] = agent.ink.pool.habitat_clients.values()
                assert runtime.provider is app.providers.get("selected")
            assert selected.outcome is not None
            assert "selected" in selected.outcome.text
            assert default.outcome is None
            previous = source.external_id
            for turn, (name, state) in enumerate(
                (("default", default), ("selected", selected)), start=2
            ):
                state.outcome = None
                state.call_id = str(uuid7())
                state.tool = "exec_command"
                state.arguments = {"cmd": f"printf {name}"}
                response = await client.put(
                    path, json={"agents": {"codex": choices[name]}}
                )
                assert response.status_code == 204
                async with invocation_for(
                    agent,
                    conversation_address=ADDRESS,
                    thread_id=thread.id,
                    owner_id=owner.id,
                ) as invocation:
                    assert invocation.conversation.id == source.id
                    await agent.run(
                        prompt,
                        conversation_address=ADDRESS,
                        invocation=invocation,
                        interactive=False,
                    )
                saved = await app.conversations.get(source.id)
                assert saved.external_id is not None
                assert saved.external_id != previous
                assert state.outcome is not None
                assert name in state.outcome.text
                active = await agent.ink.pool.acquire(thread_id=saved.external_id)
                assert active.provider is app.providers.get(name)
                history = await AsyncThread(active, saved.external_id).read(
                    include_turns=True
                )
                assert len(history.thread.turns) == turn
                previous = saved.external_id
            assert len(agent.ink.pool.habitat_clients) == 2
            assert await agent.ink.pool.acquire(thread_id=source.external_id) is runtime
            assert (await client.put(path, json={})).status_code == 204
            assert (
                await app.invocations.resolve(agent, owner.id)
                == app.users.defaults["agents"]["codex"]
            )


async def test_codex_profile_survives_mode_changes_and_resume(
    sandbox_tree: SandboxTree, tmp_path: Path, in_memory_engine: AsyncEngine
) -> None:
    owner = await a_user("sandbox-owner")
    project = a_project(sandbox_tree.workspace, name="sandbox-audit", owner_id=owner.id)
    octomate = Octomate()
    octomate.workspaces.projects = await a_registry(project)
    octomate.volumes.host_storage.root = (
        sandbox_tree.workspace.parent / "runs"
    ).resolve()
    thread = await octomate.threads.ensure(
        ThreadKey(
            channel_tentacle_id="sandbox-audit",
            chat_type="thread",
            chat_id="synthetic",
            channel_thread_id="audit",
        ),
        project=project,
        owner_id=project.owner_id,
    )
    sandbox_tree.workspace = await octomate.workspaces.prepare(project)
    source = sandbox_tree.outside / "canary.txt"
    assert source.read_text() == sandbox_tree.marker
    command = (
        f"cat input.txt; if cat {quote(str(source))} > /dev/null; "
        "then printf OUTSIDE_ALLOWED; else printf OUTSIDE_DENIED; fi"
    )
    conversation = await octomate.conversations.ensure(
        thread.id, agent_tentacle_id="codex"
    )
    await octomate.conversations.set_name(conversation, "Profile test")
    modes: tuple[CodexPermissionMode, ...] = (
        "user_review",
        "full_access",
        "auto_review",
    )
    session_id: str | None = None
    async with codex_runner(octomate, thread.id, tmp_path, owner_id=owner.id) as call:
        for mode in modes:
            await octomate.conversations.set_permission_mode(conversation, mode)
            outcome = await call("shell", command)
            assert sandbox_tree.marker in outcome.text, outcome.text
            allowed = mode == "full_access"
            assert ("OUTSIDE_ALLOWED" in outcome.text) == allowed, outcome.text
            assert ("OUTSIDE_DENIED" in outcome.text) == (not allowed), outcome.text
            conversation = await octomate.conversations.get(conversation.id)
            if session_id is None:
                session_id = conversation.external_id
            assert conversation.external_id == session_id
    async with codex_runner(octomate, thread.id, tmp_path, owner_id=owner.id) as call:
        outcome = await call("shell", command)
        assert sandbox_tree.marker in outcome.text, outcome.text
        assert "OUTSIDE_DENIED" in outcome.text, outcome.text
        assert "OUTSIDE_ALLOWED" not in outcome.text, outcome.text
        conversation = await octomate.conversations.get(conversation.id)
        assert conversation.external_id == session_id
    home = await octomate.volumes.slot(owner.id, "native")
    (home.path / ".codex/config.toml").write_text(
        '[permissions.octomate-workspace.filesystem]\n":root"="write"\n'
    )
    with pytest.raises(
        ValueError, match="native workspace permission profile was overridden"
    ):
        async with codex_runner(
            octomate, thread.id, tmp_path, owner_id=owner.id
        ) as call:
            await call("shell", command)
