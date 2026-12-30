from __future__ import annotations

from typing import get_args

import pytest
from claude_agent_sdk import PermissionMode as ClaudePermissionMode
from octomate_protocol.deepseek import (
    ErrResult,
    OkResult,
    RpcError,
)
from pydantic import ValidationError
from pydantic_ai.exceptions import AgentRunError

from octomate import Octomate
from octomate.config.agents import CodexConfig, DeepseekConfig
from tentacles.claude import ClaudeTentacle
from tentacles.codex import CodexTentacle
from tentacles.deepseek import DeepseekTentacle
from tests.agent.deepseek.test_tentacle import FakeDeepseekApi, patch_gateway


@pytest.mark.parametrize(
    ("configured", "expected"),
    [(None, "audit-only"), ("workspace-write", "workspace-write")],
)
async def test_permission_discovery_keeps_custom_names_and_descriptions(
    monkeypatch: pytest.MonkeyPatch, configured: str | None, expected: str
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset()
    FakeDeepseekApi.results["permissionPresets/catalog"] = OkResult(
        value={
            "defaultPreset": "audit-only",
            "options": [
                {
                    "value": "audit-only",
                    "name": "Audit",
                    "description": "Read without editing.",
                },
                {"value": "workspace-write", "name": "Workspace"},
            ],
        }
    )
    host = Octomate()
    tentacle = DeepseekTentacle(
        host, config=DeepseekConfig(permission_mode=configured), deps=host.managers
    )
    assert tentacle.default_permission_mode == configured
    async with tentacle:
        assert [mode.value for mode in tentacle.permission_modes] == [
            "audit-only",
            "workspace-write",
        ]
        assert tentacle.info(tentacle.catalog).permission_modes[0].name == "Audit"
        assert (
            tentacle.info(tentacle.catalog).permission_modes[0].description
            == "Read without editing."
        )
        assert tentacle.info(tentacle.catalog).default_permission_mode == expected
        assert tentacle.config.permission_mode == configured
        tentacle.check_permission_mode("audit-only")
        with pytest.raises(ValueError, match="not one of deepseek's modes"):
            tentacle.check_permission_mode("bypassPermissions")

        previous = tentacle.permission_modes
        with pytest.raises(ValueError, match="not one of deepseek's modes"):
            tentacle.set_permission_catalog((), "missing")
        assert tentacle.permission_modes == previous
        assert tentacle.default_permission_mode == expected


@pytest.mark.parametrize("options", [[], [{"value": "audit-only", "name": "Audit"}]])
async def test_permission_discovery_rejects_an_unavailable_default(
    monkeypatch: pytest.MonkeyPatch, options: list[dict[str, str]]
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset()
    FakeDeepseekApi.results["permissionPresets/catalog"] = OkResult.model_validate(
        {"value": {"options": options, "defaultPreset": "workspace-write"}}
    )
    host = Octomate()
    tentacle = DeepseekTentacle(host, config=DeepseekConfig(), deps=host.managers)
    with pytest.raises(ValueError, match="not one of deepseek's modes"):
        async with tentacle:
            pytest.fail("An unavailable default must fail startup")


async def test_permission_discovery_failure_is_not_replaced_with_a_fixed_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset()
    FakeDeepseekApi.results["permissionPresets/catalog"] = ErrResult(
        error=RpcError(code="unavailable", message="No permission service")
    )
    host = Octomate()
    tentacle = DeepseekTentacle(host, config=DeepseekConfig(), deps=host.managers)
    with pytest.RaisesGroup(
        pytest.RaisesExc(AgentRunError, match="No permission service")
    ):
        async with tentacle:
            pytest.fail("Discovery errors must fail startup")


def test_claude_catalog_uses_the_sdk_permission_vocabulary() -> None:
    assert tuple(mode.value for mode in ClaudeTentacle.permission_modes) == get_args(
        ClaudePermissionMode
    )


def test_codex_catalog_exposes_the_three_ui_presets() -> None:
    assert [(mode.value, mode.name) for mode in CodexTentacle.permission_modes] == [
        ("user_review", "Ask for approval"),
        ("auto_review", "Approve for me"),
        ("full_access", "Full access"),
    ]


@pytest.mark.parametrize("mode", ["user_review", "auto_review", "full_access"])
def test_codex_config_preserves_preset_ids(mode: str) -> None:
    config = CodexConfig.model_validate({"permission_mode": mode})
    assert config.permission_mode == mode
    assert config.model_dump(mode="json")["permission_mode"] == mode


def test_old_deny_all_config_requires_an_explicit_preset_choice() -> None:
    with pytest.raises(ValidationError, match="permission_mode"):
        CodexConfig.model_validate({"permission_mode": "deny_all"})


def test_agent_ignores_unknown_top_level_settings() -> None:
    config = CodexConfig.model_validate({"sandbox": "full_access", "mode": "hosted"})
    assert config == CodexConfig()
