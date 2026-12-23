"""A user's home memory stays with its habitat and returns on reentry."""

import json
import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path
from typing import Literal

import pytest
from httpx2 import URL
from openai_codex import CodexConfig as RuntimeConfig
from pydantic import HttpUrl
from pydantic_ai.messages import ModelMessage, ModelMessagesTypeAdapter
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.tools import DeferredToolRequests
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.config import OctomateConfig
from octomate.config.agents import ClaudeCodeConfig, CodexConfig, InklingConfig
from octomate.config.agents.common import AgentHabitatConfig
from octomate.config.habitat import (
    NativeHabitatConfig,
    SbxHabitatConfig,
    SrtHabitatConfig,
)
from octomate.config.models import ModelConfig
from octomate.habitat.base import Habitat
from octomate.habitat.sbx import SbxHabitat
from octomate.schemas.habitat import InvocationScope
from octomate.schemas.thread import ThreadKey
from octomate.types.json import JsonObject
from tentacles.claude import ClaudeTentacle
from tentacles.codex import CodexTentacle
from tentacles.inkling import InklingTentacle
from tentacles.inkling.agent import Agent
from tentacles.inkling.base import InklingOutput
from tests.agent.claude.test_driven_transcript import served
from tests.integration.native_sandbox.matrix import ToolOutcome
from tests.integration.native_sandbox.provider import (
    ProviderRequest,
    ScriptedProvider,
    local_provider,
)
from tests.integration.sbx import remove_sandbox
from tests.support.invocations import invocation_for
from tests.support.users import a_user, auth_config


@pytest.mark.timeout(600)
@pytest.mark.parametrize(
    ("harness", "codex_version"),
    [("inkling", None), ("claude", None), ("codex", "v1"), ("codex", "v2")],
)
async def test_home_memory_is_injected_only_in_the_original_habitat(
    harness: Literal["inkling", "claude", "codex"],
    codex_version: Literal["v1", "v2"] | None,
    in_memory_engine: AsyncEngine,
    sbx_cleanup: AsyncExitStack,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    image = os.environ.get("SBX_TEST_IMAGE")
    executable = os.environ.get("SRT_TEST_EXECUTABLE")
    reh = os.environ.get("SRT_TEST_REH")
    if not image or not executable or not reh:
        pytest.fail(
            "Set SBX_TEST_IMAGE, SRT_TEST_EXECUTABLE and SRT_TEST_REH for habitat switching"
        )
    host = Octomate(
        config=OctomateConfig(
            auth=auth_config(),
            habitats={
                "native": NativeHabitatConfig(),
                "srt": SrtHabitatConfig(executable=executable, reh_dir=Path(reh)),
                "sbx": SbxHabitatConfig(image=image),
            },
        )
    )
    owner, peer = await a_user("owner"), await a_user("peer")
    captured: list[str] = []
    respond = ScriptedProvider.events

    def capture(
        provider: ScriptedProvider, request: ProviderRequest
    ) -> list[JsonObject]:
        payload = request.model_dump_json()
        if "Inspect your saved memory." in payload:
            captured.append(payload)
        return respond(replace(provider, outcome=ToolOutcome("done")), request)

    async def inkling_response(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str]:
        captured.append(ModelMessagesTypeAdapter.dump_json(messages).decode())
        assert "write_memory" in {tool.name for tool in info.function_tools}
        yield "done"

    monkeypatch.setattr(ScriptedProvider, "events", capture)
    core_home = tmp_path / "core-home"
    core_home.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(core_home))
    state = ScriptedProvider("responses" if harness == "codex" else "anthropic")
    async with AsyncExitStack() as resources:
        provider_url = resources.enter_context(local_provider(state))
        base = await resources.enter_async_context(served(host))
        await resources.enter_async_context(host.lifespan(host))
        environment = Habitat.environment

        def provider_environment(habitat: Habitat) -> dict[str, str]:
            url = (
                str(URL(provider_url).copy_with(host="host.docker.internal"))
                if isinstance(habitat, SbxHabitat)
                else provider_url
            )
            return {
                **environment.__get__(habitat),
                "ANTHROPIC_BASE_URL": url,
                "ANTHROPIC_API_KEY": "synthetic-provider-key",
                "ANTHROPIC_AUTH_TOKEN": "",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            }

        monkeypatch.setattr(Habitat, "environment", property(provider_environment))
        for index, habitat_name in enumerate(("native", "srt", "sbx", "native")):
            manager = host.habitats[habitat_name]
            selection = AgentHabitatConfig(name=habitat_name)
            url = (
                str(URL(provider_url).copy_with(host="host.docker.internal"))
                if habitat_name == "sbx"
                else provider_url
            )
            tentacle: InklingTentacle | ClaudeTentacle | CodexTentacle
            if harness == "inkling":
                agent: Agent[None, InklingOutput] = Agent(
                    FunctionModel(stream_function=inkling_response),
                    deps_type=type(None),
                    output_type=[str, DeferredToolRequests],
                )
                tentacle = InklingTentacle(
                    "inkling",
                    host,
                    auth=host.auth,
                    agent=agent,
                    config=InklingConfig(
                        habitat=selection, models=[ModelConfig(name="scripted")]
                    ),
                )
            elif harness == "claude":
                tentacle = ClaudeTentacle(
                    host,
                    auth=host.auth,
                    config=ClaudeCodeConfig(habitat=selection, max_turns=2),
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
            else:
                runtime = RuntimeConfig(
                    env={"CODEX_HOME": str(core_home), "OPENAI_API_KEY": ""},
                    config_overrides=(
                        'model_provider="audit"',
                        'model="gpt-5"',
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
                    auth=host.auth,
                    config=CodexConfig(habitat=selection, runtime=runtime),
                    commands=host.commands,
                    projects=host.projects,
                    threads=host.threads,
                    files=host.files,
                    conversations=host.conversations,
                    deferred_actions=host.deferred_actions,
                    workspaces=host.workspaces,
                    users=host.users,
                    bearers=host.bearers,
                    gateway_manager=host.gateway,
                )
            if index == 0:
                host.connect(tentacle)
            else:
                host.tentacles[harness] = tentacle
                tentacle.nerves = host.nerves
            thread = await host.threads.ensure(
                ThreadKey(
                    channel_tentacle_id="memory", chat_type="dm", chat_id=str(index)
                ),
                owner_id=owner.id,
            )
            workspace = await host.workspaces.resolve(thread.id, None, owner.id)
            home = workspace.home
            assert home is not None
            directory = {
                "inkling": ".inkling/memory/main",
                "claude": ".claude/memory",
                "codex": ".codex/memories_v2"
                if codex_version == "v2"
                else ".codex/memories",
            }[harness]
            note = home.path / directory / "MEMORY.md"
            if index == 0:
                note.parent.mkdir(parents=True, exist_ok=True)
                note.write_text("OWNER_MEMORY_VISIBLE")
                other = await host.workspaces.resolve(thread.id, None, peer.id)
                other_home = other.home
                assert other_home is not None
                private = other_home.path / directory / "MEMORY.md"
                private.parent.mkdir(parents=True, exist_ok=True)
                private.write_text("OTHER_OWNER_MEMORY")
            if index == 0 and harness == "codex":
                (note.parent.parent / "config.toml").write_text(
                    f'[memories]\nversion="{codex_version}"\n'
                )
                (note.parent / "memory_summary.md").write_text("OWNER_MEMORY_VISIBLE")
            scope = InvocationScope(user_id=owner.id, conversation_id=thread.id)
            if habitat_name == "sbx":
                habitat = manager.residence(scope).habitat
                assert isinstance(habitat, SbxHabitat)
                habitat.config = habitat.config.model_copy(
                    update={"core_address": HttpUrl(base)}
                )
                sbx_cleanup.push_async_callback(remove_sandbox, habitat)
                sbx_cleanup.push_async_callback(manager.close)
            address = thread.key.address("owner")
            captured.clear()
            async with (
                tentacle,
                invocation_for(
                    tentacle,
                    conversation_address=address,
                    thread_id=thread.id,
                    owner_id=owner.id,
                ) as invocation,
            ):
                result = await tentacle.run(
                    "Inspect your saved memory.",
                    conversation_address=address,
                    invocation=invocation,
                )
                assert result.output == "done"
            assert captured, (harness, habitat_name)
            assert ("OWNER_MEMORY_VISIBLE" in captured[-1]) == (
                habitat_name == "native"
            ), (
                harness,
                habitat_name,
                captured[-1],
            )
            assert "OTHER_OWNER_MEMORY" not in captured[-1]
            assert note.read_text() == "OWNER_MEMORY_VISIBLE"
            if habitat_name != "native":
                await manager.stop(manager.residence(scope))
