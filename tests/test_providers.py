"""Unit tests for the multi-provider model registry.

Every provider here is constructed with dummy credentials so the SDK clients
build offline (no network, no ADC). Vertex is the exception — it eagerly loads
Application Default Credentials at construction — so it is covered only at the
config level.
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import httpx2
import pytest
from openai.types.responses import Response
from pydantic import JsonValue, SecretStr, ValidationError
from pydantic_ai.messages import ModelRequest, UserPromptPart
from pydantic_ai.models import (
    KnownModelName,
    ModelRequestParameters,
    override_allow_model_requests,
    parse_model_id,
)
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.bedrock import BedrockConverseModel
from pydantic_ai.models.google import GoogleModel
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIResponsesModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.profiles import ModelProfile
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings

from octomate import Octomate
from octomate.config import (
    AnthropicProviderConfig,
    ApiKeyAuth,
    BedrockProviderConfig,
    DeepSeekProviderConfig,
    GeminiProviderConfig,
    ModelConfig,
    OctomateConfig,
    OpenAIChatGPTOAuthConfig,
    OpenAICodexOAuthConfig,
    OpenAIProviderConfig,
    ProvidersConfig,
    VertexProviderConfig,
)
from octomate.config.agents import CodexConfig, InklingConfig
from octomate.inference.base import Model
from octomate.providers import ProviderHttpLogFilter, ProviderRegistry
from octomate.types.model import ModelCatalog, ModelMeta
from octomate.types.providers import AgentProbeResult, HostProvider
from tentacles.inkling.build import build_inkling
from tests.support.agents import FakeAgent


def make_registry() -> ProviderRegistry:
    return ProviderRegistry(
        ProvidersConfig(
            [
                OpenAIProviderConfig(auth=ApiKeyAuth(key=SecretStr("sk-test"))),
                DeepSeekProviderConfig(auth=ApiKeyAuth(key=SecretStr("ds-test"))),
                GeminiProviderConfig(auth=ApiKeyAuth(key=SecretStr("g-test"))),
                AnthropicProviderConfig(auth=ApiKeyAuth(key=SecretStr("sk-ant-test"))),
                BedrockProviderConfig(
                    region_name="us-east-1",
                    aws_access_key_id=SecretStr("AKIA-test"),
                    aws_secret_access_key=SecretStr("secret-test"),
                ),
            ]
        )
    )


def test_provider_log_output_hides_configuration(
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = OctomateConfig.model_validate(
        {
            "providers": [
                {
                    "type": "openai",
                    "base_url": "https://private-endpoint.example",
                    "auth": {
                        "type": "chatgpt",
                        "client_id": "private-client",
                        "access_token": "private-access",
                        "refresh_token": "private-refresh",
                    },
                    "settings": {"extra_headers": {"Authorization": "private-header"}},
                },
                {"type": "vertex", "credentials_file": "/private-credentials.json"},
                {
                    "type": "bedrock",
                    "aws_secret_access_key": "private-key",
                    "profile_name": "private-profile",
                },
            ],
        }
    )
    assert "providers=" not in repr(config)
    logger = logging.getLogger(__name__)
    logger.warning("%r", config.providers)
    for provider in config.providers:
        logger.warning("%s %r", provider, provider.auth)
    assert "OpenAIProviderConfig" in caplog.text
    assert "auth=" not in caplog.text
    assert "aws_secret_access_key=" not in caplog.text
    assert "private-" not in caplog.text
    assert config.providers.model_dump()[0]["auth"]["client_id"] == "private-client"


def test_provider_model_defaults_survive_reordered_json() -> None:
    config = ProvidersConfig.model_validate(
        {
            "openai": {
                "models": {
                    "pro:v2": {"efforts": ["low", "high"], "default_effort": "high"},
                    "basic": {},
                },
            },
            "anthropic": {
                "models": {"first": {}, "second": {}},
                "default_model": "second",
            },
            "deepseek": {},
        }
    )
    reordered = json.dumps(config.model_dump(mode="json"), sort_keys=True)
    first, second, discovered = ProvidersConfig.model_validate_json(reordered)
    assert first.default_model == "pro:v2"
    assert first.models["pro:v2"] == ModelMeta(
        efforts=("low", "high"), default_effort="high"
    )
    assert second.default_model == "second"
    assert discovered.default_model is None
    assert discovered.models == {}


def test_host_models_keep_the_sdk_default_optional() -> None:
    models = {"pro:v2": ModelMeta("Pro"), "basic": ModelMeta()}
    assert ModelCatalog(models).default_model is None
    assert ModelCatalog(models, "basic").default_model == "basic"
    host = HostProvider("host", catalog=ModelCatalog(models, "unlisted"))
    assert host.catalog.default_model == "unlisted"
    assert host.catalog.select("codex") is None
    assert "unlisted" not in host.catalog.models


def test_registry_resolves_configured_models_without_building_clients() -> None:
    registry = ProviderRegistry(
        ProvidersConfig.model_validate(
            {
                "work": {
                    "type": "openai",
                    "models": {"basic": {}, "pro:v2": {"efforts": ["high"]}},
                    "default_model": "pro:v2",
                },
                "lab": {"type": "openai", "models": {"basic": {}}},
            }
        )
    )
    work = registry.models("codex", provider="work")
    assert work.default_model == "work:pro:v2"
    assert work.select("codex") == "work:pro:v2"
    assert work.select("codex", "pro:v2") == "work:pro:v2"
    assert work.resolve("pro:v2") == "work:pro:v2"
    assert work.resolve("work:pro:v2") == "work:pro:v2"
    assert work.models["work:pro:v2"].efforts == ("high",)
    assert work.resolve("lab:basic") is None
    assert work.resolve("missing") is None
    assert not registry.providers


def test_connect_transfers_discovery_without_sharing_the_previous_host_login() -> None:
    agent = FakeAgent(id="local", injected_models={"work:basic": "basic"})
    previous = agent.deps.providers.discovered[agent.id]
    previous.name = "work"
    previous.available = True

    app = Octomate()
    app.connect(agent)
    assert agent.runtime_model("work:basic") == "basic"
    assert agent.catalog.default_model == "work:basic"
    assert agent.catalog is previous.catalog
    assert app.providers.host_provider(agent.id) is None
    assert previous.available


def test_registry_scopes_discovery_to_the_agent_without_advertising_a_login() -> None:
    registry = ProviderRegistry(
        ProvidersConfig.model_validate({"work": {"type": "openai"}})
    )
    registry.register_models(
        "local",
        ModelCatalog(
            {
                "one:shared": ModelMeta(),
                "two:shared": ModelMeta(),
                "two:only": ModelMeta(),
            },
            default_model="two:only",
        ),
    )
    local = registry.models("local")
    assert local == registry.models("local", provider="work")
    assert local is registry.discovered["local"].catalog
    assert registry.host_provider("local") is None
    assert local.resolve("shared") is None
    with pytest.raises(ValueError, match="does not serve model 'shared'"):
        local.select("local", "shared")
    assert local.resolve("two:shared") == "two:shared"
    assert local.resolve("only") == "two:only"
    assert not registry.models("other").models
    registry.register_models(
        "other", ModelCatalog({"independent": ModelMeta()}, default_model="independent")
    )
    assert not registry.host_providers
    with pytest.raises(ValueError, match="Unknown provider"):
        registry.models("local", provider="removed")
    registry.register_models("local", ModelCatalog({"one:shared": ModelMeta()}))
    refreshed = registry.models("local")
    assert refreshed.default_model is None
    assert refreshed.resolve("shared") == "one:shared"
    assert refreshed.resolve("only") is None
    assert local.resolve("only") == "two:only"
    assert registry.models("other").default_model == "independent"


@pytest.mark.parametrize(
    ("settings", "error"),
    [
        ({"default_model": "missing"}, "default_model"),
        ({"models": {"basic": {}}, "default_model": "missing"}, "default_model"),
        ({"models": {"bad id": {}}}, "models"),
        (
            {"models": {"basic": {"efforts": ["low"], "default_effort": "high"}}},
            "default_effort",
        ),
    ],
)
def test_provider_rejects_invalid_models(
    settings: dict[str, JsonValue], error: str
) -> None:
    with pytest.raises(ValidationError, match=error):
        OpenAIProviderConfig.model_validate(settings)


def test_registry_resolves_configured_names_without_adding_defaults() -> None:
    first = OpenAIProviderConfig(name="companyxx")
    second = OpenAIProviderConfig(name="other")
    config = ProvidersConfig([first, second])
    registry = ProviderRegistry(config)
    assert registry.resolve("companyxx") is first
    assert registry.resolve("other") is second
    assert registry.resolve("openai").auth is None
    assert list(config) == [first, second]


def test_explicit_assignment_cannot_resolve_a_builtin_model_alias() -> None:
    provider = OpenAIProviderConfig(name="openai")
    registry = ProviderRegistry(ProvidersConfig([provider]))
    assert registry.resolve("openai", configured_only=True) is provider
    assert registry.resolve("openai-chat") is provider
    with pytest.raises(ValueError, match="Unknown provider 'openai-chat'"):
        registry.resolve("openai-chat", configured_only=True)


async def test_named_providers_can_share_an_api_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = OctomateConfig.model_validate(
        {
            "providers": [
                {
                    "name": "glm",
                    "type": "openai-chat",
                    "base_url": "https://glm.example/v1",
                    "auth": {"type": "api_key", "key": "glm-key"},
                    "models": {"glm-5": {"description": "GLM direct"}},
                    "settings": {"temperature": 0.3},
                },
                {
                    "name": "work",
                    "type": "openai-chat",
                    "base_url": "https://gateway.example/v1",
                    "auth": {"type": "api_key", "key": "work-key"},
                    "models": {"glm-5": {"description": "GLM via gateway"}},
                },
            ],
            "tentacles": {
                "inkling": {
                    "type": "inkling",
                    "models": [{"name": "glm:glm-5"}, {"name": "work:glm-5"}],
                    "naming_model": {
                        "name": "glm:small",
                        "settings": {"temperature": 0.1},
                    },
                }
            },
        }
    )
    registry = ProviderRegistry(config.providers)
    host = Octomate(config=config)
    agent = config.tentacles["inkling"]
    assert isinstance(agent, InklingConfig)
    inkling = build_inkling(
        "inkling", agent, host, deps=replace(host.managers, providers=registry)
    )
    assert inkling.deps.providers is registry
    glm = inkling.runtime_model("glm:glm-5")
    work = inkling.runtime_model("work:glm-5")
    naming = inkling.naming_model
    assert isinstance(glm, OpenAIChatModel)
    assert isinstance(work, OpenAIChatModel)
    assert isinstance(glm, Model)
    assert isinstance(work, Model)
    assert glm.meta.description == "GLM direct"
    assert work.meta.description == "GLM via gateway"
    catalog = registry.models("inkling")
    assert catalog.default_model == "glm:glm-5"
    assert catalog.models == {"glm:glm-5": glm.meta, "work:glm-5": work.meta}
    assert isinstance(naming, OpenAIChatModel)
    again = inkling.runtime_model("glm:glm-5")
    assert isinstance(again, OpenAIChatModel)
    assert again is not glm
    assert again.client is glm.client
    assert naming.client is glm.client
    assert work.client is not glm.client
    assert registry.get("work") is work.provider
    assert naming.model_name == "small"
    assert dict(naming.settings or {})["temperature"] == 0.1
    assert dict(glm.settings or {})["temperature"] == 0.3
    assert "temperature" not in (work.settings or {})
    assert registry.provider_hosts == {"glm.example", "gateway.example"}

    def complete(
        request: httpx2.Request, **kwargs: bool | httpx2.Auth
    ) -> httpx2.Response:
        return httpx2.Response(
            200,
            request=request,
            json={
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "created": 1,
                "model": "glm-5",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "ok"},
                    }
                ],
            },
        )

    send = AsyncMock(side_effect=complete)
    monkeypatch.setattr(httpx2.AsyncClient, "send", send)
    for model, host_name, key in (
        (glm, "glm.example", "glm-key"),
        (work, "gateway.example", "work-key"),
    ):
        with override_allow_model_requests(True):
            result = await model.request(
                [ModelRequest(parts=[UserPromptPart("hello")])],
                None,
                ModelRequestParameters(),
            )
        assert result.text == "ok"
        request = send.call_args.args[0]
        assert str(request.url) == f"https://{host_name}/v1/chat/completions"
        assert request.headers["authorization"] == f"Bearer {key}"
        assert json.loads(request.content)["model"] == "glm-5"


def test_legacy_mapping_uses_the_default_provider_name() -> None:
    providers = ProvidersConfig.model_validate({"openai": {"api_key": "test-key"}})
    assert providers.root == [
        OpenAIProviderConfig(auth=ApiKeyAuth(key=SecretStr("test-key")))
    ]
    model = ProviderRegistry(providers).build_model(ModelConfig(name="openai:gpt-4o"))
    assert isinstance(model, OpenAIResponsesModel)
    assert model.client.api_key == "test-key"


def test_provider_api_key_alias_in_list_and_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OCTOMATE__PROVIDERS__ANTHROPIC__API_KEY", "private-key")
    providers = ProvidersConfig.model_validate(
        [{"type": "anthropic", "api_key": "private-key"}]
    )
    assert providers == OctomateConfig().providers
    assert providers.root[0].auth == ApiKeyAuth(key=SecretStr("private-key"))
    assert "private-" not in repr(providers) + providers.model_dump_json()
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://localhost:5000")
    provider = ProviderRegistry(providers).get("anthropic")
    assert provider is not None
    assert provider.base_url.rstrip("/") == "https://api.anthropic.com"


def test_provider_oauth_aliases_fill_yaml_auth(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OCTOMATE_HOME", str(tmp_path))
    (tmp_path / "providers.yaml").write_text(
        """providers:
  personal:
    type: openai
    auth: {type: chatgpt, client_id: client}
  work:
    type: openai
    auth: {type: codex, account_id: account}
"""
    )
    for name in ("PERSONAL", "WORK"):
        prefix = f"OCTOMATE__PROVIDERS__{name}__OAUTH_"
        monkeypatch.setenv(f"{prefix}ACCESS_TOKEN", f"private-access-{name}")
        monkeypatch.setenv(f"{prefix}REFRESH_TOKEN", f"private-refresh-{name}")
    monkeypatch.setenv("OCTOMATE__PROVIDERS__PERSONAL__OAUTH_ID_TOKEN", "private-id")
    providers = OctomateConfig().providers
    auth = {provider.name: provider.auth for provider in providers}
    assert auth["personal"] == OpenAIChatGPTOAuthConfig(
        client_id="client",
        access_token=SecretStr("private-access-PERSONAL"),
        refresh_token=SecretStr("private-refresh-PERSONAL"),
        id_token=SecretStr("private-id"),
    )
    assert auth["work"] == OpenAICodexOAuthConfig(
        account_id="account",
        access_token=SecretStr("private-access-WORK"),
        refresh_token=SecretStr("private-refresh-WORK"),
    )
    assert "private-" not in repr(providers) + providers.model_dump_json()


def test_oauth_alias_requires_an_auth_type() -> None:
    with pytest.raises(
        ValidationError, match=r"OAuth tokens require auth\.type"
    ) as error:
        ProvidersConfig.model_validate(
            [{"type": "openai", "oauth_access_token": "private-access"}]
        )
    assert "private-" not in str(error.value)


async def test_host_provider_name_uses_the_connected_tentacle_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = Octomate(
        config=OctomateConfig.model_validate(
            {
                "providers": [{"name": "octomate-codex", "type": "openai"}],
            }
        )
    )
    agent = app.connect(FakeAgent(id="local-cli", octomate=app))
    agent.config = CodexConfig(host_provider=False)
    app.providers.register_models(
        agent.id, ModelCatalog({"basic": ModelMeta()}, default_model="basic")
    )
    await app.providers.discover_host_providers(app.agents)
    assert app.providers.discovered[agent.id].catalog.default_model == "basic"
    assert not app.providers.host_providers
    assert "agent_provider" not in app.invocations.options(agent)
    agent.config = CodexConfig(host_provider=True)
    monkeypatch.setattr(
        CodexConfig,
        "probe_host_provider",
        lambda _: AgentProbeResult("credentials detected", HostProvider("codex")),
    )
    await app.providers.discover_host_providers(app.agents)
    assert app.providers.host_providers == {"local-cli": "octomate-local-cli"}
    assert app.providers.discovered[agent.id].available
    assert app.providers.discovered[agent.id].catalog.default_model == "basic"
    assert app.invocations.options(agent)["agent_provider"] == "codex"

    monkeypatch.setattr(
        CodexConfig, "probe_host_provider", lambda _: AgentProbeResult("signed out")
    )
    await app.providers.discover_host_providers(app.agents)
    assert not app.providers.host_providers
    assert app.providers.models(agent.id).resolve("basic") == "basic"
    assert app.providers.discovered[agent.id].name == "codex"
    assert not app.providers.discovered[agent.id].available
    assert app.providers.host_provider(agent.id) is None
    assert "agent_provider" not in app.invocations.options(agent)

    app.connect(FakeAgent(id="codex", octomate=app))
    with pytest.raises(ValueError, match=r"octomate-codex.*reserved for the host"):
        await app.providers.discover_host_providers(app.agents)


def test_duplicate_provider_names_are_rejected() -> None:
    with pytest.raises(ValidationError, match="Duplicate provider"):
        ProvidersConfig.model_validate(
            [
                {"name": "work", "type": "openai"},
                {"name": "work", "type": "anthropic"},
            ]
        )


def test_chatgpt_override_from_deployment_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name, value in {
        "TYPE": "chatgpt",
        "CLIENT_ID": "client",
        "ACCESS_TOKEN": "private-access",
        "REFRESH_TOKEN": "private-refresh",
        "ID_TOKEN": "private-id",
        "SCOPE": "openid offline_access",
    }.items():
        monkeypatch.setenv(f"OCTOMATE__PROVIDERS__OPENAI__AUTH__{name}", value)
    (provider,) = OctomateConfig().providers
    assert isinstance(provider, OpenAIProviderConfig)
    assert isinstance(provider.auth, OpenAIChatGPTOAuthConfig)
    assert provider.auth.client_id == "client"
    assert provider.auth.access_token.get_secret_value() == "private-access"
    assert provider.auth.refresh_token.get_secret_value() == "private-refresh"
    assert provider.auth.id_token == SecretStr("private-id")
    assert provider.auth.scope == "openid offline_access"
    assert "private-" not in repr(provider) + provider.model_dump_json()


def test_codex_override_preserves_model_defaults() -> None:
    provider = OpenAIProviderConfig(
        auth=OpenAICodexOAuthConfig(
            account_id="account",
            access_token=SecretStr("private-access"),
            refresh_token=SecretStr("private-refresh"),
        ),
    )
    assert provider.settings == OpenAIProviderConfig().settings
    assert "private-" not in repr(provider) + provider.model_dump_json()
    assert OpenAIProviderConfig.model_validate(provider.model_dump()) == provider
    assert ProvidersConfig.model_validate([provider.model_dump()]).root == [provider]

    registry = ProviderRegistry(ProvidersConfig([provider]))
    with pytest.raises(ValueError, match="codex OAuth"):
        registry.build_provider("openai")


@pytest.mark.parametrize(
    "auth",
    [
        {"type": "api_key", "key": ""},
        {"type": "codex", "client_id": "client"},
        {"type": "chatgpt", "account_id": "account"},
        {"type": "unknown"},
        {"key": "private-key"},
    ],
)
def test_invalid_provider_auth_hides_secrets(auth: dict[str, str]) -> None:
    with pytest.raises(ValidationError, match=r"openai\.auth") as error:
        ProvidersConfig.model_validate([{"type": "openai", "auth": auth}])
    assert "private-" not in str(error.value)


@pytest.mark.parametrize(
    "provider", ["openai-chat", "anthropic", "deepseek", "gemini", "vertex", "bedrock"]
)
def test_unsupported_oauth_is_rejected(provider: str) -> None:
    auth = {
        "type": "chatgpt",
        "client_id": "client",
        "access_token": "private-access",
        "refresh_token": "private-refresh",
    }
    with pytest.raises(ValidationError):
        ProvidersConfig.model_validate([{"type": provider, "auth": auth}])


def test_provider_and_auth_ignore_extra_fields() -> None:
    providers = ProvidersConfig.model_validate(
        {
            "openai": {
                "api_key": "legacy-key",
                "extra_setting": True,
                "auth": {
                    "type": "api_key",
                    "key": "selected-key",
                    "access_token": "unused",
                },
            }
        }
    )
    assert providers.model_dump(exclude_unset=True) == [
        {
            "name": "openai",
            "type": "openai",
            "auth": {"type": "api_key", "key": SecretStr("selected-key")},
        }
    ]


def test_inkling_derives_metadata_without_configured_claims() -> None:
    config = InklingConfig.model_validate(
        {
            "models": [
                {"name": "openai:gpt-5.2", "settings": {"thinking": "medium"}},
                {"name": "openai:gpt-5-mini", "settings": {"thinking": "xhigh"}},
            ],
        }
    )

    host = Octomate()
    tentacle = build_inkling(
        "inkling",
        config,
        host,
        deps=replace(host.managers, providers=make_registry()),
    )

    assert tentacle.catalog.models["openai:gpt-5.2"].default_effort == "medium"
    assert tentacle.catalog.models["openai:gpt-5-mini"].default_effort == "xhigh"
    assert tentacle.catalog.models["openai:gpt-5.2"].efforts == (
        "minimal",
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    )
    assert (
        tentacle.routes(tentacle.catalog)[0].meta
        == tentacle.catalog.models["openai:gpt-5.2"]
    )
    meta = tentacle.catalog.models["openai:gpt-5.2"]
    meta.check_effort(tentacle.id, "openai:gpt-5.2", "high")
    with pytest.raises(ValueError, match="does not take effort"):
        meta.check_effort(tentacle.id, "openai:gpt-5.2", "ultra")


@pytest.mark.parametrize(
    ("name", "supports_thinking"),
    [
        ("openai:gpt-6.1-sol", True),
        ("openai:gpt-6.2-astra", True),
        ("openai:gpt-6.2-sol", True),
        ("openai:gpt-6.3-astra", True),
        ("openai:gpt-4o", False),
        ("openai:unknown-future-model", False),
        ("deepseek:deepseek-v4-flash", True),
        ("anthropic:claude-sonnet-5-5", True),
        ("google:gemini-3.8-flash", True),
        ("bedrock:anthropic.claude-sonnet-4-5-20250929-v1:0", True),
    ],
)
def test_model_metadata_matches_adapter_thinking_support(
    name: str, supports_thinking: bool
) -> None:
    model = make_registry().build_model(
        ModelConfig(name=name, settings=ModelSettings(thinking="high"))
    )
    assert isinstance(model, Model)
    meta = model.meta
    assert bool(meta.efforts) is supports_thinking
    assert meta.default_effort == ("high" if supports_thinking else None)
    assert meta.description == model.model_name
    _, request = model.prepare_request(None, ModelRequestParameters())
    assert request.thinking == ("high" if supports_thinking else None)


@pytest.mark.parametrize("thinking", [None, True, False])
def test_model_metadata_does_not_invent_a_default_effort(thinking: bool | None) -> None:
    model = TestModel(
        profile=ModelProfile(thinking_always_enabled=True),
        settings=ModelSettings(thinking=thinking) if thinking is not None else None,
    )
    meta = ModelMeta.from_model(model)
    assert "high" in meta.efforts
    assert meta.default_effort is None


@pytest.mark.parametrize("name", ["gpt-6.2-astra", "gpt-6.2-sol"])
async def test_openai_62_sends_configured_high_effort(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = make_registry().build_model(
        ModelConfig(name=f"openai:{name}", settings=ModelSettings(thinking="high"))
    )
    assert isinstance(model, OpenAIResponsesModel)
    response = Response.model_validate(
        {
            "id": "resp-test",
            "object": "response",
            "created_at": 0,
            "model": name,
            "status": "completed",
            "parallel_tool_calls": True,
            "tool_choice": "auto",
            "tools": [],
            "output": [
                {
                    "type": "message",
                    "id": "msg-test",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {"type": "output_text", "text": "ok", "annotations": []}
                    ],
                }
            ],
        }
    )
    create = AsyncMock(return_value=response)
    monkeypatch.setattr(model.client.responses, "create", create)
    with override_allow_model_requests(True):
        result = await model.request(
            [ModelRequest(parts=[UserPromptPart("hello")])],
            None,
            ModelRequestParameters(),
        )
    assert result.text == "ok"
    assert create.call_args.kwargs["reasoning"]["effort"] == "high"


@pytest.mark.parametrize("icon_url", [None, "/custom-agent.svg", ""])
def test_inkling_build_keeps_configured_icon(icon_url: str | None) -> None:
    config = InklingConfig.model_validate(
        {"models": [{"name": "openai:gpt-5.2"}], "icon_url": icon_url}
    )
    host = Octomate()
    tentacle = build_inkling(
        "inkling",
        config,
        host,
        deps=replace(host.managers, providers=make_registry()),
    )
    assert tentacle.info(tentacle.catalog).icon_url == icon_url
    config.icon_url = "/updated-agent.svg"
    assert tentacle.info(tentacle.catalog).icon_url == "/updated-agent.svg"


@pytest.mark.parametrize(
    "name",
    ["xai:grok-3", "openai-responses:gpt-6.2-sol", "openai-decisions:gpt-6-luna"],
)
def test_unsupported_provider_prefix_is_rejected(name: str) -> None:
    with pytest.raises(ValidationError, match="unsupported model provider prefix"):
        OctomateConfig(
            tentacles={"inkling": InklingConfig(models=[ModelConfig(name=name)])}
        )
    with pytest.raises(ValueError, match="unsupported model provider"):
        make_registry().build_model(ModelConfig(name=name))


def test_inkling_rejects_unknown_naming_provider() -> None:
    agent = InklingConfig(
        models=[ModelConfig(name="openai:gpt-4o")],
        naming_model=ModelConfig(name="missing:small"),
    )
    with pytest.raises(ValidationError, match="missing:small"):
        OctomateConfig(tentacles={"inkling": agent})


@pytest.mark.parametrize("configured", [True, False])
@pytest.mark.parametrize("prefix", ["openai", "openai-chat"])
def test_inkling_naming_model_uses_registry_settings_without_adding_a_route(
    configured: bool,
    prefix: str,
) -> None:
    registry = ProviderRegistry(
        ProvidersConfig(
            [
                OpenAIProviderConfig(
                    auth=ApiKeyAuth(key=SecretStr("sk-test")),
                    base_url="https://naming.example/v1",
                )
            ]
        )
    )
    config = InklingConfig.model_validate(
        {
            "models": [{"name": "test"}],
            **(
                {
                    "naming_model": {
                        "name": f"{prefix}:gpt-5-mini",
                        "settings": {"temperature": 0.2},
                    }
                }
                if configured
                else {}
            ),
        }
    )
    host = Octomate()
    tentacle = build_inkling(
        "inkling", config, host, deps=replace(host.managers, providers=registry)
    )
    assert list(tentacle.catalog.models) == ["test"]
    if not configured:
        assert tentacle.naming_model is None
        return
    model = tentacle.naming_model
    expected = OpenAIResponsesModel if prefix == "openai" else OpenAIChatModel
    assert isinstance(model, expected)
    assert model.model_name == "gpt-5-mini"
    assert str(model.client.base_url) == "https://naming.example/v1/"
    assert model.client.api_key == "sk-test"
    settings = dict(model.settings or {})
    assert settings["temperature"] == 0.2
    assert settings["openai_prompt_cache_retention"] == "24h"


def test_model_without_provider_uses_pydantic_ai_default() -> None:
    config = ModelConfig(name="test", settings={"temperature": 0.5})
    model = make_registry().build_model(config)
    assert config.provider is None
    assert isinstance(model, TestModel)
    assert model.model_name == "test"
    assert model.settings == {"temperature": 0.5}


def test_inkling_selects_responses_alongside_other_providers() -> None:
    config = InklingConfig.model_validate(
        {
            "models": [
                {"name": "deepseek:deepseek-chat"},
                {
                    "name": "openai:gpt-6.1-terra",
                    "settings": {"thinking": "medium"},
                },
                {"name": "anthropic:claude-sonnet-4-6"},
            ],
        }
    )
    host = Octomate()
    tentacle = build_inkling(
        "inkling",
        config,
        host,
        deps=replace(host.managers, providers=make_registry()),
    )

    assert tentacle.catalog.select(tentacle.id) == "deepseek:deepseek-chat"
    for configured in config.models:
        assert tentacle.catalog.select(tentacle.id, configured.name) == configured.name
    model = tentacle.runtime_model("openai:gpt-6.1-terra")
    assert isinstance(model, OpenAIResponsesModel)
    assert dict(model.settings or {})["thinking"] == "medium"


@pytest.mark.parametrize(
    ("name", "provider", "model_cls"),
    [
        ("openai:gpt-5.2", "openai", OpenAIResponsesModel),
        ("openai-chat:gpt-5.2", "openai-chat", OpenAIChatModel),
        ("openai:gpt-6.2-astra", "openai", OpenAIResponsesModel),
        ("openai:gpt-6.2-sol", "openai", OpenAIResponsesModel),
        ("openai:gpt-6.1-terra", "openai", OpenAIResponsesModel),
        ("openai:gpt-6.1-sol", "openai", OpenAIResponsesModel),
        ("openai:gpt-6-astra", "openai", OpenAIResponsesModel),
        ("openai:gpt-6-sol", "openai", OpenAIResponsesModel),
        ("openai:gpt-6-luna", "openai", OpenAIResponsesModel),
        ("openai:gpt-6-cyber", "openai", OpenAIResponsesModel),
        ("deepseek:deepseek-chat", "deepseek", OpenAIChatModel),
        ("google:gemini-3-flash-preview", "google", GoogleModel),
        ("anthropic:claude-sonnet-4-6", "anthropic", AnthropicModel),
        (
            "bedrock:us.anthropic.claude-3-5-sonnet-20240620-v1:0",
            "bedrock",
            BedrockConverseModel,
        ),
    ],
)
def test_build_model_dispatches_to_provider(
    name: KnownModelName, provider: str, model_cls: type
) -> None:
    config = ModelConfig(name=name)
    model = make_registry().build_model(config)
    assert config.provider == provider
    assert isinstance(model, model_cls)
    assert model.model_name == parse_model_id(name)[1]


def test_bedrock_model_name_with_colon_is_preserved() -> None:
    name = "bedrock:us.anthropic.claude-3-5-sonnet-20240620-v1:0"
    model = make_registry().build_model(ModelConfig(name=name))
    assert model.model_name == parse_model_id(name)[1]


def test_anthropic_cache_breakpoints_are_default() -> None:
    model = make_registry().build_model(ModelConfig(name="anthropic:claude-sonnet-4-6"))
    assert model.settings == {
        "anthropic_cache_tool_definitions": True,
        "anthropic_cache_instructions": True,
        "anthropic_cache": True,
    }


def test_bedrock_cache_breakpoints_are_default() -> None:
    model = make_registry().build_model(
        ModelConfig(
            name="bedrock:us.anthropic.claude-3-5-sonnet-20240620-v1:0",
        )
    )
    assert model.settings == {
        "bedrock_cache_tool_definitions": True,
        "bedrock_cache_instructions": True,
        "bedrock_cache_messages": True,
    }


@pytest.mark.parametrize("prefix", ["openai", "openai-chat"])
def test_openai_cache_retention_is_default(prefix: str) -> None:
    model = make_registry().build_model(ModelConfig(name=f"{prefix}:gpt-5.2"))
    assert model.settings == {"openai_prompt_cache_retention": "24h"}


def test_deepseek_has_no_cache_settings() -> None:
    model = make_registry().build_model(ModelConfig(name="deepseek:deepseek-chat"))
    assert not model.settings


def test_per_model_settings_merge_with_provider_defaults() -> None:
    model = make_registry().build_model(
        ModelConfig(
            name="anthropic:claude-sonnet-4-6",
            settings={"temperature": 0.5, "max_tokens": 1024},
        )
    )
    settings = dict(model.settings or {})
    assert settings["temperature"] == 0.5  # per-model setting applied
    assert settings["max_tokens"] == 1024
    assert settings["anthropic_cache_instructions"] is True  # provider default kept
    # Unset settings don't leak through.
    assert "top_p" not in settings


def test_unknown_model_setting_is_dropped() -> None:
    # ModelConfig.settings is a pydantic-ai ModelSettings TypedDict, so keys that
    # aren't declared ModelSettings fields are dropped during validation.
    model = make_registry().build_model(
        ModelConfig.model_validate(
            {
                "name": "openai:gpt-5.2",
                "settings": {"temperature": 0.5, "not_a_real_setting": 1},
            }
        )
    )
    settings = dict(model.settings or {})
    assert settings["temperature"] == 0.5
    assert "not_a_real_setting" not in settings
    assert settings["openai_prompt_cache_retention"] == "24h"  # provider default kept


def test_model_settings_thinking_reaches_built_model() -> None:
    # `thinking` is a per-model setting (the inkling default lives in model.settings);
    # it is baked into the built model by the registry.
    model = make_registry().build_model(
        ModelConfig(
            name="openai:gpt-5.2",
            settings={"thinking": "medium"},
        )
    )
    assert dict(model.settings or {})["thinking"] == "medium"


def test_providers_are_built_once_and_cached() -> None:
    registry = make_registry()
    registry.build_model(ModelConfig(name="openai:gpt-5.2"))
    provider = registry.providers["openai"]
    registry.build_model(ModelConfig(name="openai:gpt-5.2"))
    assert registry.providers["openai"] is provider


def test_runtime_model_uses_provider_metadata_by_exact_id() -> None:
    registry = ProviderRegistry(
        ProvidersConfig.model_validate(
            [
                {
                    "name": "work",
                    "type": "openai",
                    "api_key": "work-key",
                    "models": {
                        "basic": {},
                        "pro:v2": {
                            "efforts": ["low", "high"],
                            "default_effort": "high",
                        },
                    },
                    "default_model": "pro:v2",
                }
            ]
        )
    )
    model = registry.build_model(ModelConfig(name="work:pro:v2"))
    provider = registry.get("work")
    assert provider is not None
    assert isinstance(model, Model)
    assert model.provider is provider
    assert provider.api_format == "openai-responses"
    assert provider.default_model == model.model_name == "pro:v2"
    assert model.meta == ModelMeta(efforts=("low", "high"), default_effort="high")
    assert model.meta is provider.models["pro:v2"]
    basic = registry.build_model(ModelConfig(name="work:basic"))
    assert isinstance(basic, Model)
    assert basic.meta == ModelMeta()


@pytest.mark.parametrize("codex_first", [False, True])
def test_codex_and_inkling_share_the_named_responses_provider(
    codex_first: bool,
) -> None:
    registry = ProviderRegistry(
        ProvidersConfig.model_validate(
            [{"name": "work", "type": "openai", "api_key": "work-key"}]
        )
    )
    model = ModelConfig(name="work:gpt-5.2")
    if codex_first:
        provider = registry.get("work")
        assert registry.provider_hosts == {"api.openai.com"}
        responses = registry.build_model(model)
    else:
        responses = registry.build_model(model)
        provider = registry.get("work")
    assert provider is not None
    assert isinstance(responses, OpenAIResponsesModel)
    assert responses.provider is provider
    assert responses.client is provider.client
    assert responses.system == provider.name == "work"
    assert (
        responses.profile
        == OpenAIResponsesModel(
            responses.model_name, provider=OpenAIProvider(openai_client=provider.client)
        ).profile
    )


def test_provider_keys_and_formats_are_independent_of_sdk_names() -> None:
    config = ProvidersConfig.model_validate(
        [
            {"name": "work", "type": "openai", "api_key": "work-key"},
            {"name": "chat", "type": "openai-chat", "api_key": "chat-key"},
            {"name": "team", "type": "anthropic", "api_key": "team-key"},
            {"name": "lab", "type": "anthropic", "api_key": "lab-key"},
        ]
    )
    registry = ProviderRegistry(config)
    for entry in config:
        provider = registry.get(entry.name)
        assert provider is not None
        assert provider.key == entry.name
        assert provider.api_format == entry.api_format
        assert registry.providers[provider.key] is provider

    team = registry.providers["team"]
    lab = registry.providers["lab"]
    assert team.name == lab.name == "anthropic"
    assert team.client is not lab.client


def test_chat_alias_reuses_the_client_without_becoming_a_configured_provider() -> None:
    registry = make_registry()
    chat = registry.build_model(ModelConfig(name="openai-chat:gpt-5.2"))
    assert isinstance(chat, OpenAIChatModel)
    assert chat.provider is registry.get("openai")
    with pytest.raises(ValueError, match="Unknown provider"):
        registry.get("openai-chat")


def test_chat_alias_cannot_reuse_an_unrelated_configured_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "chat-key")
    registry = ProviderRegistry(
        ProvidersConfig.model_validate(
            [{"name": "openai", "type": "anthropic", "api_key": "other-key"}]
        )
    )
    other = registry.build_provider("openai")
    chat = registry.build_model(ModelConfig(name="openai-chat:gpt-5.2"))
    assert isinstance(chat, OpenAIChatModel)
    assert chat.provider is not other
    assert chat.client.api_key == "chat-key"


def test_vertex_config_defaults_to_global_location() -> None:
    # Vertex needs ADC to construct, so assert the config default that preserves
    # the prior GoogleProvider(location="global") behavior instead of building.
    assert VertexProviderConfig().location == "global"


def test_provider_hosts_from_built_providers() -> None:
    registry = make_registry()
    assert registry.provider_hosts == set()  # nothing built yet
    registry.build_model(ModelConfig(name="openai:gpt-5.2"))
    registry.build_model(ModelConfig(name="deepseek:deepseek-chat"))
    assert registry.provider_hosts == {"api.openai.com", "api.deepseek.com"}


def httpx_request_record(level: int, method: str, url: str) -> logging.LogRecord:
    # Mirrors HTTPX2's own request log call so the filter reads the URL from args[1].
    return logging.LogRecord(
        "httpx2",
        level,
        __file__,
        1,
        'HTTP Request: %s %s "%s %d %s"',
        (method, httpx2.URL(url), "HTTP/1.1", 200, "OK"),
        None,
    )


def test_http_log_filter_keeps_providers_and_drops_others() -> None:
    registry = make_registry()
    registry.build_model(ModelConfig(name="deepseek:deepseek-chat"))
    log_filter = ProviderHttpLogFilter(registry)

    provider_call = httpx_request_record(
        logging.INFO, "POST", "https://api.deepseek.com/v1/chat/completions"
    )
    lark_call = httpx_request_record(
        logging.INFO, "PUT", "https://open.feishu.cn/open-apis/cardkit/v1/cards/x"
    )
    lark_warning = httpx_request_record(
        logging.WARNING, "PUT", "https://open.feishu.cn/open-apis/cardkit/v1/cards/x"
    )
    no_args = logging.LogRecord("httpx2", logging.INFO, __file__, 1, "msg", None, None)

    assert log_filter.filter(provider_call) is True
    assert log_filter.filter(lark_call) is False
    assert log_filter.filter(lark_warning) is True  # warnings always pass
    assert log_filter.filter(no_args) is False  # unparseable request records drop
