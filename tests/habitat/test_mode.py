from __future__ import annotations

import importlib
from contextlib import AsyncExitStack
from copy import copy
from dataclasses import fields
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import anyio
import pytest
from pydantic import ValidationError
from pydantic_ai.models.test import TestModel
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate.base import Octomate
from octomate.config.agents import AgentConfig
from octomate.config.agents.common import AgentHabitatConfig
from octomate.config.base import OctomateConfig
from octomate.config.habitat import (
    NativeHabitatConfig,
    SbxHabitatConfig,
    SrtHabitatConfig,
)
from octomate.habitat import (
    HabitatError,
    HostedHabitat,
    PublishedHabitat,
)
from octomate.habitat.native import NativeHabitat
from octomate.habitat.sbx import SbxHabitat
from octomate.habitat.srt import SrtHabitat
from octomate.managers.habitat import HabitatPool
from octomate.nerve import Nerve
from octomate.schemas.habitat import InvocationScope
from octomate.schemas.user import HabitatPreferences
from octomate.tentacles.agent import AgentTentacle
from tests.habitat.test_contracts import IMAGE
from tests.support.agents import FakeAgent
from tests.support.managers import a_workspace_manager
from tests.support.users import a_user

SRT = {"type": "srt", "reh_dir": "/runtime"}


@pytest.mark.parametrize(
    ("habitat", "codex", "claude", "inkling"),
    [
        (None, "native", "native", "native"),
        ({"type": "native"}, "native", "native", "native"),
        (SRT, "workspace", "hosted", "workspace"),
        ({"type": "sbx", "image": IMAGE}, "hosted", "hosted", "workspace"),
    ],
)
def test_factory_builds_every_harness_without_launching_a_habitat(
    monkeypatch: pytest.MonkeyPatch,
    habitat: dict[str, str] | None,
    codex: str,
    claude: str,
    inkling: str,
) -> None:
    application = importlib.import_module("octomate.app")
    acp_habitat = "local" if habitat and habitat["type"] == "srt" else "native"
    config = OctomateConfig.model_validate(
        {
            **(
                {}
                if habitat is None
                else {"habitats": {"native": habitat, "local": {"type": "native"}}}
            ),
            "tentacles": {
                "claude": {"type": "claude"},
                "codex": {"type": "codex"},
                "deepseek": {"type": "deepseek"},
                "inkling": {
                    "type": "inkling",
                    "models": [{"name": "openai:gpt-4.1-mini"}],
                },
                "external": {
                    "type": "acp_agent",
                    "provider": {"command": "unused-agent"},
                    "habitat": {"name": acp_habitat},
                },
            },
        }
    )
    monkeypatch.setattr(application, "config", config)
    cli = Mock(side_effect=AssertionError("Binding must not launch a VM"))
    monkeypatch.setattr(SbxHabitat, "cli", cli)
    with (
        patch("logfire.configure"),
        patch("logging.basicConfig"),
        patch(
            "octomate.providers.ProviderRegistry.build_model", return_value=TestModel()
        ),
    ):
        app = application.create_app()
    assert {
        name: app.habitats.resolve(agent, agent.config.habitat)[1]
        for name, agent in app.agents.items()
    } == {
        "codex": codex,
        "claude": claude,
        "deepseek": codex,
        "inkling": inkling,
        "external": "native" if acp_habitat == "local" else claude,
    }
    assert AgentTentacle.habitable == ("native",)
    assert app.agents["codex"].habitable == ("native", "workspace", "hosted")
    assert app.agents["claude"].habitable == ("native", "hosted")
    assert app.agents["inkling"].habitable == ("native", "workspace")
    assert app.agents["external"].habitable == ("native", "hosted")
    assert app.agents["deepseek"].habitable == app.agents["codex"].habitable
    assert OctomateConfig.model_validate_json(config.model_dump_json()) == config
    assert app.habitats.pool("native").config == config.habitats["native"]
    for agent in app.agents.values():
        assert app.habitats.resolve(agent, agent.config.habitat)[
            0
        ] is app.habitats.pool(agent.config.habitat.name)
    assert all(not pool.residences for pool in app.habitats.pools.values())
    cli.assert_not_called()


def test_native_only_agent_cannot_inherit_managed_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    application = importlib.import_module("octomate.app")
    config = OctomateConfig.model_validate(
        {
            "habitats": {"tools": SRT},
            "tentacles": {"codex": {"type": "codex", "habitat": {"name": "tools"}}},
        }
    )
    app = Octomate(config=config)
    agent = application.build_tentacle("codex", config.tentacles["codex"], app)
    assert isinstance(agent, AgentTentacle)
    monkeypatch.delattr(type(agent), "habitable")
    with pytest.raises(ValueError, match=r"supports.*native"):
        app.connect(agent)
    assert not app.agents
    assert all(not pool.residences for pool in app.habitats.pools.values())


def test_native_is_the_default_provider() -> None:
    assert OctomateConfig().habitats["native"] == NativeHabitatConfig()


async def test_agent_defaults_follow_the_deployment_without_changing_saved_preferences(
    in_memory_engine: AsyncEngine,
) -> None:
    owner = await a_user()
    first = Octomate()
    first.connect(FakeAgent(id="assistant"))
    native = HabitatPreferences(name="native", mode="native")
    assert first.users.preference(await first.users.saved_preferences(owner.id))[
        "agents"
    ]["assistant"] == {"habitat": native, "model": "test"}
    assert await first.users.saved_preferences(owner.id) == {}
    await first.users.update_preferences(
        owner.id, {"agents": {"assistant": {"provider": "saved"}}}
    )

    second = Octomate(
        config=OctomateConfig(
            habitats={"tools": SrtHabitatConfig(reh_dir=Path("/runtime"))}
        )
    )
    second.connect(
        FakeAgent(
            id="assistant",
            config=AgentConfig.model_validate(
                {"type": "fake", "habitat": {"name": "tools"}}
            ),
        )
    )
    tools = HabitatPreferences(name="tools", mode="workspace")
    assert second.users.preference()["agents"]["assistant"] == {
        "habitat": tools,
        "model": "test",
    }
    assert second.users.preference(await second.users.saved_preferences(owner.id))[
        "agents"
    ]["assistant"] == {
        "habitat": tools,
        "model": "test",
        "provider": "saved",
    }
    assert await second.users.saved_preferences(owner.id) == {
        "agents": {"assistant": {"provider": "saved"}}
    }
    await second.users.update_preferences(
        owner.id, {"agents": {"assistant": {"habitat": native, "provider": "saved"}}}
    )
    assert second.users.preference(await second.users.saved_preferences(owner.id))[
        "agents"
    ]["assistant"] == {
        "habitat": native,
        "model": "test",
        "provider": "saved",
    }
    assert second.users.preference()["agents"]["assistant"] == {
        "habitat": tools,
        "model": "test",
    }


def test_habitat_allows_explicit_mode_on_a_named_backend() -> None:
    config = OctomateConfig.model_validate(
        {
            "habitats": {"tools": {**SRT, "modes": ["workspace"]}},
            "tentacles": {
                "codex": {
                    "type": "codex",
                    "habitat": {"name": "tools", "mode": "workspace"},
                }
            },
        }
    )
    agent = config.tentacles["codex"]
    assert isinstance(agent, AgentConfig)
    assert agent.habitat.name == "tools"
    assert agent.habitat.mode == "workspace"
    habitat = config.habitats["tools"]
    assert isinstance(habitat, SrtHabitatConfig)
    assert habitat.modes == ("workspace",)
    assert SrtHabitatConfig(reh_dir=Path("/runtime")).modes == ("workspace", "hosted")
    assert SbxHabitatConfig(image=IMAGE).modes == ("hosted", "workspace")


@pytest.mark.parametrize(
    ("habitat", "settings", "agent", "mode", "reason"),
    [
        ("native", {}, "codex", "workspace", "native"),
        (
            "srt",
            {"reh_dir": "/runtime", "modes": ["workspace"]},
            "claude",
            "hosted",
            "hosted",
        ),
    ],
)
def test_config_rejects_explicit_modes_disabled_by_the_habitat(
    habitat: str,
    settings: dict[str, str | list[str]],
    agent: str,
    mode: str | None,
    reason: str,
) -> None:
    with pytest.raises(ValidationError, match=reason):
        OctomateConfig.model_validate(
            {
                "habitats": {habitat: {"type": habitat, **settings}},
                "tentacles": {
                    agent: {"type": agent, "habitat": {"name": habitat, "mode": mode}}
                },
            }
        )


@pytest.mark.parametrize(
    ("habitat", "settings", "agent", "mode", "reason"),
    [
        ("srt", {"modes": ["workspace"]}, "claude", None, "enables.*workspace"),
        ("srt", {}, "claude", "workspace", "does not support workspace"),
        ("srt", {}, "codex", "hosted", "nested OS sandbox"),
        ("srt", {"modes": ["hosted"]}, "codex", None, "nested OS sandbox"),
        ("srt", {}, "deepseek", "hosted", "TCP port publishing"),
    ],
)
def test_tentacle_rejects_disabled_or_unimplemented_modes(
    habitat: str,
    settings: dict[str, str | list[str]],
    agent: str,
    mode: str | None,
    reason: str,
) -> None:
    application = importlib.import_module("octomate.app")
    config = OctomateConfig.model_validate(
        {
            "habitats": {habitat: {"type": habitat, "reh_dir": "/runtime", **settings}},
            "tentacles": {
                agent: {"type": agent, "habitat": {"name": habitat, "mode": mode}}
            },
        }
    )
    app = Octomate(config=config)
    with pytest.raises(ValueError, match=reason):
        app.connect(application.build_tentacle(agent, config.tentacles[agent], app))


def test_managed_habitats_support_hosting_independently_of_transport() -> None:
    srt = SrtHabitat(
        mode="workspace",
        config=SrtHabitatConfig(reh_dir=Path("/runtime")),
        user_id=uuid7(),
        host_path=Path("/srt"),
    )
    sbx = SbxHabitat(
        mode="hosted",
        config=SbxHabitatConfig(image=IMAGE),
        user_id=uuid7(),
        host_path=Path("/sbx"),
    )
    for habitat in (srt, sbx):
        assert isinstance(habitat, HostedHabitat)
    assert not SrtHabitat.os_sandbox
    assert SbxHabitat.os_sandbox
    assert not isinstance(srt, PublishedHabitat)
    assert isinstance(sbx, PublishedHabitat)


async def test_default_scope_reuses_the_habitat_without_granting_new_access(
    tmp_path: Path,
) -> None:
    sbx = SbxHabitat(
        mode="hosted",
        config=SbxHabitatConfig(image=IMAGE),
        user_id=uuid7(),
        host_path=tmp_path,
    )
    native = NativeHabitat(mode="native", host_path=tmp_path)
    async with native.scope(tmp_path) as scoped_native:
        assert scoped_native is native
    cwd = Path("/volumes/projects/example")
    async with sbx.scope(
        cwd, additional_dirs=(Path("/volumes/attachments"),)
    ) as scoped:
        assert scoped is sbx
    assert sbx.protected_paths is None
    with pytest.raises(HabitatError, match="per-invocation"):
        async with sbx.scope(cwd, read_only=True):
            pytest.fail("A read-only request must not receive a writable workspace")
    with pytest.raises(HabitatError, match="per-invocation"):
        async with sbx.scope(cwd, read_paths=(tmp_path,)):
            pytest.fail("Host access requires an explicit implementation")


def test_habitat_types_are_class_metadata_and_native_instances_have_distinct_ids() -> (
    None
):
    for cls, habitat_type in (
        (NativeHabitat, "native"),
        (SbxHabitat, "sbx"),
        (SrtHabitat, "srt"),
    ):
        assert cls.type == habitat_type
        assert "type" not in {f.name for f in fields(cls)}
    first, second = NativeHabitat(mode="native"), NativeHabitat(mode="native")
    identifier = first.id
    assert first.id == identifier
    assert first.id != second.id


async def test_native_invocation_shares_runtime_identity_and_cleanup() -> None:
    workspaces = a_workspace_manager()
    pool = HabitatPool(
        name="native",
        config=NativeHabitatConfig(),
        nerve=Nerve(),
        workspaces=workspaces,
        volumes=workspaces.volumes,
    )
    scope = InvocationScope(user_id=uuid7(), conversation_id=uuid7())
    retained = pool.residence(scope).habitat
    invocation = copy(retained)
    assert invocation.id == retained.id
    assert invocation.reh is retained.reh
    async with AsyncExitStack() as stack:
        paths = await invocation.prepare_reh(stack)
        await retained.resources.aclose()
        assert await anyio.Path(paths.runtime).is_dir()
    assert not await anyio.Path(paths.runtime).exists()


def test_unknown_agent_habitat_is_rejected() -> None:
    with pytest.raises(ValidationError, match="selects unknown habitat 'missing'"):
        OctomateConfig.model_validate(
            {"tentacles": {"codex": {"type": "codex", "habitat": {"name": "missing"}}}}
        )


@pytest.mark.parametrize(("field", "value"), [("name", "other"), ("mode", "hosted")])
def test_habitat_preferences_must_be_replaced_as_a_pair(field: str, value: str) -> None:
    preference = HabitatPreferences(name="tools", mode="workspace")
    with pytest.raises(ValidationError, match="frozen"):
        setattr(preference, field, value)


def test_habitat_override_must_be_enabled_and_supported_by_the_agent() -> None:
    application = importlib.import_module("octomate.app")
    config = OctomateConfig.model_validate(
        {
            "habitats": {
                "native": {"type": "native"},
                "tools": SRT,
            },
            "tentacles": {"claude": {"type": "claude"}},
        }
    )
    app = Octomate(config=config)
    agent = application.build_tentacle("claude", config.tentacles["claude"], app)
    assert isinstance(agent, AgentTentacle)
    with pytest.raises(ValueError, match="unknown habitat 'missing'"):
        app.habitats.resolve(agent, HabitatPreferences(name="missing", mode="hosted"))
    with pytest.raises(ValueError, match=r"enables.*native.*requested.*hosted"):
        app.habitats.resolve(agent, HabitatPreferences(name="native", mode="hosted"))
    with pytest.raises(ValueError, match="does not support workspace"):
        app.habitats.resolve(agent, HabitatPreferences(name="tools", mode="workspace"))
    assert all(not pool.residences for pool in app.habitats.pools.values())


def test_agent_requires_a_structured_habitat_selection() -> None:
    with pytest.raises(ValidationError, match="habitat"):
        OctomateConfig.model_validate(
            {"tentacles": {"codex": {"type": "codex", "habitat": "native"}}}
        )


@pytest.mark.parametrize("name", ["", "../shared", "mixed name", "x" * 49])
def test_habitat_names_are_safe_runtime_identifiers(name: str) -> None:
    with pytest.raises(ValidationError):
        OctomateConfig.model_validate({"habitats": {name: {"type": "native"}}})


async def test_agents_share_selected_pool_per_user_and_shutdown_all_pools(
    monkeypatch: pytest.MonkeyPatch, in_memory_engine: AsyncEngine
) -> None:
    application = importlib.import_module("octomate.app")
    config = OctomateConfig.model_validate(
        {
            "habitats": {
                "local-srt": SRT,
                "shared-sbx": {"type": "sbx", "image": IMAGE},
                "other-sbx": {"type": "sbx", "image": IMAGE},
            },
            "tentacles": {
                "claude": {"type": "claude", "habitat": {"name": "local-srt"}},
                "codex": {"type": "codex", "habitat": {"name": "shared-sbx"}},
                "deepseek": {"type": "deepseek", "habitat": {"name": "shared-sbx"}},
            },
        }
    )
    monkeypatch.setattr(application, "config", config)
    sbx_start, sbx_stop = AsyncMock(), AsyncMock()
    srt_start, srt_stop = AsyncMock(), AsyncMock()
    monkeypatch.setattr(SbxHabitat, "prepare", sbx_start)
    monkeypatch.setattr(SbxHabitat, "stop", sbx_stop)
    monkeypatch.setattr(SrtHabitat, "prepare", srt_start)
    monkeypatch.setattr(SrtHabitat, "stop", srt_stop)
    with patch("logfire.configure"), patch("logging.basicConfig"):
        app = application.create_app()
    codex_pool = app.users.defaults["agents"]["codex"]["habitat"].name
    deepseek_pool = app.users.defaults["agents"]["deepseek"]["habitat"].name
    claude_pool = app.users.defaults["agents"]["claude"]["habitat"].name
    assert codex_pool == deepseek_pool == "shared-sbx"
    assert claude_pool == "local-srt"
    owner = InvocationScope(user_id=uuid7(), conversation_id=uuid7())
    sibling = owner.model_copy(update={"conversation_id": uuid7()})
    other_user = owner.model_copy(update={"user_id": uuid7()})
    async with app.lifespan(app):
        async with (
            app.habitats.pool(codex_pool).enter(owner, uuid7()) as first,
            app.habitats.pool(deepseek_pool).enter(sibling, uuid7()) as shared,
            app.habitats.pool(deepseek_pool).enter(
                other_user, uuid7()
            ) as separate_user,
            app.habitats.pool(claude_pool).enter(owner, uuid7()) as srt,
            app.habitats.pool("other-sbx").enter(owner, uuid7()) as separate_pool,
        ):
            assert first is shared
            assert isinstance(first.habitat, SbxHabitat)
            assert first.habitat.name == "shared-sbx"
            assert len(first.invocations) == 2
            assert first is not separate_user
            assert first is not separate_pool
            assert isinstance(srt.habitat, SrtHabitat)
            assert (
                len({r.habitat.id for r in (first, separate_user, separate_pool, srt)})
                == 4
            )
            assert sbx_start.await_count == 3
            srt_start.assert_awaited_once()
        assert first.idle is not None
    assert app.habitats.closed
    assert sbx_stop.await_count == 3
    srt_stop.assert_awaited_once()
    assert all(
        not residence.needs_cleanup
        for pool in app.habitats.pools.values()
        for residence in pool.residences.values()
    )


@pytest.mark.parametrize("agent", ["claude", "codex", "deepseek", "inkling"])
def test_srt_accepts_supported_agents(agent: str) -> None:
    config = OctomateConfig.model_validate(
        {
            "habitats": {"native": SRT},
            "tentacles": {
                agent: {
                    "type": agent,
                    **({"models": [{"name": "test"}]} if agent == "inkling" else {}),
                }
            },
        }
    )
    assert config.tentacles[agent].enabled


def test_acp_rejects_hosted_execution_without_nested_sandboxing() -> None:
    application = importlib.import_module("octomate.app")
    config = OctomateConfig.model_validate(
        {
            "habitats": {
                "native": {"type": "native"},
                "workspace": SRT,
                "vm": {"type": "sbx", "image": IMAGE},
            },
            "tentacles": {
                "custom": {
                    "type": "acp_agent",
                    "provider": {"command": "custom-acp"},
                }
            },
        }
    )
    app = Octomate(config=config)
    app.connect(application.build_tentacle("custom", config.tentacles["custom"], app))
    agent = app.agents["custom"]
    (catalog,) = app.invocations.options(agent)["catalogs"]
    assert {(c.habitat.name, c.habitat.mode) for c in catalog["choices"]} == {
        ("native", "native"),
        ("vm", "hosted"),
    }
    with pytest.raises(ValueError, match="OS sandbox"):
        app.habitats.resolve(agent, AgentHabitatConfig(name="workspace"))
    with pytest.raises(ValueError, match=r"OS sandbox.*saved preferences"):
        app.invocations.validate(
            agent, {"habitat": HabitatPreferences(name="workspace", mode="hosted")}
        )


@pytest.mark.parametrize("field", ["os_sandbox", "builtin_sandbox"])
def test_habitat_rejects_removed_sandbox_switch(field: str) -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        OctomateConfig.model_validate({"habitats": {"native": {**SRT, field: False}}})


def test_sbx_provider_round_trips() -> None:
    config = OctomateConfig.model_validate(
        {"habitats": {"native": {"type": "sbx", "image": IMAGE, "cpus": 4}}}
    )
    assert config.habitats["native"] == SbxHabitatConfig(image=IMAGE, cpus=4)
    assert OctomateConfig.model_validate_json(config.model_dump_json()) == config


def test_srt_provider_round_trips() -> None:
    config = OctomateConfig.model_validate({"habitats": {"native": SRT}})
    assert config.habitats["native"] == SrtHabitatConfig(reh_dir=Path("/runtime"))
    assert OctomateConfig.model_validate_json(config.model_dump_json()) == config


@pytest.mark.parametrize(
    "habitat",
    [
        {"image": IMAGE},
        {},
        {"provider": "native"},
        {**SRT, "modes": []},
        {**SRT, "modes": ["native"]},
        {**SRT, "version": "unsupported"},
        {"type": "cloud", "image": IMAGE},
        {"type": "sbx"},
        {"type": "native", "image": IMAGE},
        [{"type": "sbx", "image": IMAGE}],
    ],
)
def test_invalid_providers_are_rejected(
    habitat: dict[str, str] | list[dict[str, str]],
) -> None:
    with pytest.raises(ValidationError):
        OctomateConfig.model_validate({"habitats": {"native": habitat}})


@pytest.mark.parametrize("provider", [SbxHabitat, SrtHabitat])
async def test_each_user_gets_one_habitat_shared_by_their_invocations(
    monkeypatch: pytest.MonkeyPatch,
    provider: type[SbxHabitat] | type[SrtHabitat],
) -> None:
    workspaces = a_workspace_manager()
    pool = HabitatPool(
        name="default",
        config=SbxHabitatConfig(image=IMAGE, idle_timeout=60)
        if provider is SbxHabitat
        else SrtHabitatConfig(reh_dir=Path("/runtime")),
        nerve=Nerve(),
        workspaces=workspaces,
        volumes=workspaces.volumes,
    )
    monkeypatch.setattr(provider, "prepare", AsyncMock())
    stop = AsyncMock()
    monkeypatch.setattr(provider, "stop", stop)
    owner = InvocationScope(user_id=uuid7(), conversation_id=uuid7())
    peer = owner.model_copy(update={"conversation_id": uuid7()})
    other = owner.model_copy(update={"user_id": uuid7()})
    try:
        async with (
            pool.enter(owner, uuid7()) as first,
            pool.enter(peer, uuid7()) as shared,
            pool.enter(other, uuid7()) as separate,
        ):
            assert first is shared
            assert first is not separate
            assert first.habitat.id != separate.habitat.id
            assert len(first.invocations) == 2
            assert len(separate.invocations) == 1
        await pool.stop(first)
        assert first.status.phase == "stopped"
        assert separate.status.phase == "ready"
        assert separate.needs_cleanup
        stop.assert_awaited_once()
    finally:
        await pool.close()
    assert separate.status.phase == "stopped"
    assert stop.await_count == 2


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        (
            {**SRT, "modes": ["hosted", "workspace"]},
            "workspace",
        ),
        (
            {"type": "sbx", "image": IMAGE, "modes": ["workspace", "hosted"]},
            "workspace",
        ),
        ({"type": "sbx", "image": IMAGE, "modes": ["hosted"]}, "hosted"),
    ],
)
def test_agent_uses_first_compatible_configured_mode(
    settings: dict[str, str | list[str]], expected: str
) -> None:
    application = importlib.import_module("octomate.app")
    config = OctomateConfig.model_validate(
        {
            "habitats": {"execution": settings},
            "tentacles": {
                "codex": {
                    "type": "codex",
                    "habitat": {"name": "execution"},
                }
            },
        }
    )
    app = Octomate(config=config)
    agent = application.build_tentacle("codex", config.tentacles["codex"], app)
    assert isinstance(agent, AgentTentacle)
    pool = app.habitats.pool("execution")
    assert (
        pool.residence(
            InvocationScope(user_id=uuid7(), conversation_id=uuid7())
        ).habitat.mode
        == pool.config.modes[0]
    )
    assert app.habitats.resolve(agent, agent.config.habitat) == (
        pool,
        expected,
    )
