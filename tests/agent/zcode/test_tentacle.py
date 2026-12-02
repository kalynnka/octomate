"""ZCode registration and model discovery share the ACP execution contract."""

import importlib
import json
import sys
from pathlib import Path
from unittest.mock import patch

import acp
import pytest
from octomate_protocol.config import HabitatType
from pydantic import JsonValue, SecretStr, ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.config import OctomateConfig, ZcodeConfig
from octomate.tentacles.zcode import ZcodeTentacle
from tests.habitat.test_contracts import IMAGE

SERVER = Path(__file__).resolve().parents[2] / "cli/zcode/fixtures/server.py"


@pytest.fixture
def zcode_config(tmp_path: Path) -> ZcodeConfig:
    return ZcodeConfig(
        habitat="confined",
        command=sys.executable,
        args=[str(SERVER)],
        gateway=False,
        env={"ZCODE_TEST_ROOT": SecretStr(str(tmp_path))},
    )


@pytest.mark.parametrize("provider", ["native", "sbx"])
def test_only_srt_is_supported(provider: str, zcode_config: ZcodeConfig) -> None:
    with pytest.raises(ValidationError, match="does not support"):
        OctomateConfig.model_validate(
            {
                "habitats": {
                    "confined": {
                        "provider": provider,
                        **({"image": IMAGE} if provider == "sbx" else {}),
                    }
                },
                "tentacles": {"zcode": zcode_config},
            }
        )
    assert ZcodeConfig.habitat_types == (HabitatType.workspace,)
    assert "habitat_types" not in zcode_config.model_dump()


@pytest.mark.parametrize("enabled", [True, False])
def test_factory_registers_zcode_and_channel_binding(
    enabled: bool, zcode_config: ZcodeConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    zcode_config.enabled = enabled
    config = OctomateConfig.model_validate(
        {
            "habitats": {"confined": {"provider": "srt"}},
            "tentacles": {
                "zcode": zcode_config,
                **(
                    {"trunkline": {"type": "trunkline", "agents": ["zcode"]}}
                    if enabled
                    else {}
                ),
            },
        }
    )
    application = importlib.import_module("octomate.app")
    monkeypatch.setattr(application, "config", config)
    with patch("logfire.configure"), patch("logging.basicConfig"):
        app = application.create_app()
    assert ("zcode" in app.agents) == enabled
    if enabled:
        agent = app.agents["zcode"]
        assert isinstance(agent, ZcodeTentacle)
        assert agent.type == "zcode"
        assert agent.info.id == "zcode"
        assert "ZCode" in agent.info.description
        assert agent.config.provider.execution == "habitat"
        assert agent.habitats is app.habitats["confined"]
        assert app.channels["trunkline"].config.agents == ["zcode"]


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"command": " "}, "non-empty"),
        ({"command": "zcode", "account": "bigmodel"}, "require builtin_config"),
        ({"command": "zcode", "builtin_config": "relative.json"}, "absolute path"),
    ],
)
def test_runtime_configuration_is_explicit(
    values: dict[str, str], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        ZcodeConfig.model_validate(values)


async def test_catalog_refresh_updates_routes_and_retains_last_complete_catalog(
    zcode_config: ZcodeConfig, tmp_path: Path, in_memory_engine: AsyncEngine
) -> None:
    app = Octomate(
        config=OctomateConfig.model_validate(
            {"habitats": {"confined": {"provider": "srt"}}}
        )
    )
    agent = app.connect(
        ZcodeTentacle(
            "zcode",
            app,
            config=zcode_config,
            auth=app.auth,
            habitats=app.habitats["confined"],
        )
    )
    async with agent:
        assert set(agent.models) == {"personal/model", "personal/other"}
        assert agent.info.default_model == "personal/model"
        assert agent.model_meta["personal/other"].default_effort == "high"
        initial_routes = agent.info.routes
        settings: dict[str, JsonValue] = {
            "mode": {"current": "guarded"},
            "planEnabled": True,
            "model": {
                "current": {"providerId": "personal", "modelId": "new"},
                "available": [
                    {
                        "ref": {"providerId": "personal", "modelId": "new"},
                        "label": "New model",
                        "description": "New capability",
                        "reasoning": {
                            "levels": [{"value": "low", "label": "Low"}],
                            "defaultLevel": "low",
                        },
                    },
                    {
                        "ref": {"providerId": "personal", "modelId": "other"},
                        "label": "Other",
                        "reasoning": {
                            "levels": [{"value": "high", "label": "High"}],
                            "defaultLevel": "high",
                        },
                    },
                ],
            },
            "thoughtLevel": {
                "enabled": True,
                "current": "low",
                "available": [{"value": "low", "label": "Low"}],
            },
        }
        (tmp_path / "catalog.json").write_text(json.dumps(settings))
        await agent.discover_models()
        assert set(agent.models) == {"personal/new", "personal/other"}
        assert agent.info.default_model == "personal/new"
        assert agent.model_meta["personal/new"].description == "New capability"
        assert agent.model_meta["personal/new"].efforts == ("low",)
        assert agent.model_meta["personal/new"].default_effort == "low"
        assert agent.model_meta["personal/other"].efforts == ("high",)
        assert agent.model_meta["personal/other"].default_effort == "high"
        assert agent.info.routes != initial_routes
        with pytest.raises(ValueError, match="does not serve model"):
            agent.resolve_model("personal/model")
        routes = agent.info.routes
        settings["model"] = {"current": None, "available": []}
        (tmp_path / "catalog.json").write_text(json.dumps(settings))
        with pytest.raises(acp.RequestError) as error:
            await agent.discover_models()
        assert "no available default model" in str(error.value.data)
        assert agent.info.routes == routes
        assert agent.info.default_model == "personal/new"


@pytest.mark.parametrize("mode", ["plan", "auto", "invalid"])
def test_permission_configuration_excludes_plan_and_internal_mode(mode: str) -> None:
    with pytest.raises(ValidationError):
        ZcodeConfig.model_validate({"command": "zcode", "permission_mode": mode})
