from types import TracebackType
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from claude_agent_sdk import ClaudeAgentOptions
from octomate_protocol.deepseek import (
    OkResult,
)
from openai_codex import CodexConfig as RuntimeConfig
from openai_codex.errors import MethodNotFoundError
from openai_codex.generated.v2_all import (
    ApiKeyLoginAccountParams,
    ConfigReadResponse,
    ModelListResponse,
    ModelProviderListResponse,
)
from openai_codex.generated.v2_all import (
    Model as CodexModel,
)
from openai_codex.models import InitializeResponse
from pydantic import HttpUrl
from pydantic_ai.models.test import TestModel
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config.agents import ClaudeCodeConfig, CodexConfig, DeepseekConfig
from octomate.config.agents.codex import CodexReasoningEffort
from octomate.config.channels import FastapiChannelConfig
from octomate.config.providers import ProvidersConfig
from octomate.providers import ProviderRegistry
from octomate.schemas.model import ModelMeta
from octomate.tentacles.agent import AgentTentacle
from octomate.tentacles.fastapi import FastapiTentacle
from octomate.types.providers import HostProvider, ProviderAuthType
from tentacles.claude import ClaudeTentacle
from tentacles.claude import ink as claude_ink
from tentacles.codex import CodexTentacle
from tentacles.codex.client import SharedCodex
from tentacles.deepseek import DeepseekTentacle
from tentacles.inkling import InklingTentacle
from tests.agent.deepseek.test_tentacle import (
    KEY,
    FakeDeepseekApi,
    calls_of,
    patch_gateway,
    turn_events,
)
from tests.support.agents import inkling_config
from tests.support.invocations import invocation_for
from tests.support.managers import FakeConversationManager, host_with_conversations


@pytest.mark.parametrize("provider", [None, "firstParty", "bedrock"])
async def test_claude_uses_native_model_metadata(
    monkeypatch: pytest.MonkeyPatch, provider: str | None
) -> None:
    client = AsyncMock()
    client.get_server_info.return_value = {
        "account": {"apiProvider": provider},
        "models": [
            {
                "value": "future-model",
                "displayName": "Future",
                "description": "From the harness",
                "supportedEffortLevels": ["low", "high", "max"],
            },
            {"value": "default", "displayName": "Account default"},
            {"value": "small", "displayName": "Small", "supportsEffort": False},
        ],
    }
    client.__aenter__.return_value = client
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", MagicMock(return_value=client))
    prefix = "bedrock" if provider == "bedrock" else "anthropic"
    host = Octomate()
    tentacle = ClaudeTentacle(
        host,
        auth=host.auth,
        config=ClaudeCodeConfig(),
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

    async with tentacle:
        assert tentacle.default_model == f"{prefix}:default"
        assert tentacle.resolve_model() is None
        assert tentacle.models[f"{prefix}:default"] == "default"
        assert tentacle.info.default_model == f"{prefix}:default"
        assert tentacle.model_meta[f"{prefix}:future-model"] == ModelMeta(
            "From the harness", efforts=("low", "high", "max")
        )
        assert tentacle.model_meta[f"{prefix}:default"] == ModelMeta("Account default")
        assert tentacle.model_meta[f"{prefix}:small"].efforts == ()
        assert [route.meta.efforts for route in tentacle.routes] == [
            ("low", "high", "max"),
            (),
            (),
        ]
    client.query.assert_not_called()


@pytest.mark.parametrize("fails", [False, True])
async def test_claude_discovery_claims_its_session_through_client_cleanup(
    monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    host = Octomate()
    tentacle = ClaudeTentacle(
        host,
        auth=host.auth,
        config=ClaudeCodeConfig(),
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
    client = AsyncMock()
    factory = MagicMock(return_value=client)
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", factory)

    async def enter() -> AsyncMock:
        options = factory.call_args.kwargs["options"]
        assert isinstance(options, ClaudeAgentOptions)
        assert options.session_id is not None
        assert options.extra_args == {"safe-mode": None, "no-session-persistence": None}
        assert options.strict_mcp_config is True
        assert tentacle.driven_sessions == {options.session_id: 1}
        return client

    async def info() -> dict[str, list[dict[str, str]]]:
        assert tentacle.driven_sessions
        if fails:
            raise RuntimeError("Not logged in")
        return {"models": [{"value": "model", "displayName": "Model"}]}

    async def leave(
        _exc_type: type[BaseException] | None,
        _exc_value: BaseException | None,
        _traceback: TracebackType | None,
    ) -> bool:
        assert tentacle.driven_sessions
        return False

    client.__aenter__.side_effect = enter
    client.get_server_info.side_effect = info
    client.__aexit__.side_effect = leave

    if fails:
        with pytest.raises(RuntimeError, match="Not logged in"):
            await tentacle.discover_models()
    else:
        await tentacle.discover_models()

    client.__aexit__.assert_awaited_once()
    assert tentacle.driven_sessions == {}


def codex_model(
    name: str, *, default: bool = False, hidden: bool = False
) -> CodexModel:
    return CodexModel.model_validate(
        {
            "id": name,
            "model": name,
            "displayName": name,
            "description": "Native description",
            "inputModalities": ["text", "image"],
            "isDefault": default,
            "hidden": hidden,
            "defaultReasoningEffort": "high",
            "supportedReasoningEfforts": [
                {"reasoningEffort": level, "description": level}
                for level in ("none", "high", "max", "ultra", "future-effort")
            ],
        }
    )


@pytest.mark.parametrize(
    ("configured_model", "provider", "auth", "override", "expected_url"),
    [
        (
            "future-model",
            "custom",
            "oauth",
            "https://proxy.example/v1?secret=private",
            "https://proxy.example/v1",
        ),
        (None, "octomate-native", "oauth", None, None),
        (None, None, "oauth", None, None),
        ("unlisted-model", None, "api_key", None, None),
        (None, None, "api_key", "https://proxy.example/private-key", None),
        (None, None, "oauth", "https://proxy.example/v1", "https://proxy.example/v1"),
        (None, None, None, None, None),
    ],
)
async def test_codex_reads_provider_configured_default_and_every_catalog_page(
    codex_catalog: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    configured_model: str | None,
    provider: str | None,
    auth: ProviderAuthType | None,
    override: str | None,
    expected_url: str | None,
) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", "https://unrelated-sdk.example/v1")
    codex_catalog.request.side_effect = [
        ConfigReadResponse.model_validate(
            {
                "config": {
                    "model": configured_model,
                    "model_provider": provider,
                    "openai_base_url": "https://ignored.example/v1",
                },
                "origins": {},
            }
        ),
        ModelProviderListResponse.model_validate(
            {
                "defaultProviderId": "other",
                "canChangeDefault": True,
                "data": [
                    {
                        "id": "other",
                        "name": "Other",
                        "baseUrl": "https://other.example/v1",
                        "settings": {"type": "openai"},
                        "canEdit": False,
                    },
                    {
                        "id": provider or "openai",
                        "name": "Display name",
                        "baseUrl": override,
                        "settings": {"type": "openai"},
                        "canEdit": False,
                    },
                ],
            }
        ),
        ModelListResponse(
            data=[codex_model("recommended", default=True)], next_cursor="page-2"
        ),
        ModelListResponse(
            data=[codex_model("future-model"), codex_model("hidden", hidden=True)]
        ),
    ]
    prefix = provider or "openai"
    host = Octomate()
    tentacle = CodexTentacle(
        host,
        config=CodexConfig(),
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
    detected = HostProvider("codex", "openai-responses", auth)
    host.providers.discovered[tentacle.id] = detected
    async with tentacle:
        assert detected.base_url == (HttpUrl(expected_url) if expected_url else None)
        assert detected.auth_type == (auth if provider is None else None)
        assert tentacle.models == {
            f"{prefix}:recommended": "recommended",
            f"{prefix}:future-model": "future-model",
        }
        assert tentacle.default_model == f"{prefix}:{configured_model or 'recommended'}"
        assert (
            tentacle.info.default_model
            == f"{prefix}:{configured_model or 'recommended'}"
        )
        assert tentacle.resolve_model() is None
        assert tentacle.model_meta[f"{prefix}:future-model"] == ModelMeta(
            "Native description",
            efforts=("none", "high", "max", "ultra", "future-effort"),
            default_effort="high",
        )
        assert [route.meta.efforts for route in tentacle.routes] == [
            ("none", "high", "max", "ultra", "future-effort"),
            ("none", "high", "max", "ultra", "future-effort"),
        ]
        assert codex_catalog.request.call_args_list[1].args == (
            "modelProvider/list",
            {},
        )
        assert codex_catalog.request.call_args_list[3].args == (
            "model/list",
            {"includeHidden": False, "cursor": "page-2"},
        )
    codex_catalog.initialize.assert_awaited_once()
    codex_catalog.close.assert_awaited_once()


@pytest.mark.parametrize(
    ("name", "runtime_id", "store", "allowed"),
    [
        ("team.east", "octomate-team%2Eeast", "ephemeral", True),
        ("openai", "octomate-openai", "ephemeral", True),
        ("openai", "octomate-openai", "file", False),
        ("openai", "other", "ephemeral", False),
    ],
)
async def test_codex_logs_in_only_to_the_assigned_ephemeral_provider(
    codex_catalog: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    runtime_id: str,
    store: str,
    allowed: bool,
) -> None:
    providers = ProviderRegistry(
        ProvidersConfig.model_validate(
            [{"name": name, "type": "openai", "api_key": "test-key"}]
        )
    )
    client = SharedCodex(
        RuntimeConfig(),
        handler=AsyncMock(),
        instrument=False,
        provider=providers.get(name),
    )
    monkeypatch.setattr(client, "_client", codex_catalog)
    codex_catalog.initialize.return_value = InitializeResponse(
        userAgent="codex/0.160.0"
    )
    settings = ConfigReadResponse.model_validate(
        {
            "config": {
                "model_provider": runtime_id,
                "cli_auth_credentials_store": store,
            },
            "origins": {},
        }
    )
    codex_catalog.request.side_effect = [settings]
    if not allowed:
        with pytest.raises(RuntimeError, match="ephemeral credentials"):
            await client.start()
        codex_catalog.account_login_start.assert_not_awaited()
        codex_catalog.close.assert_awaited_once()
        return
    async with client:
        codex_catalog.account_login_start.assert_awaited_once()
        login = codex_catalog.account_login_start.call_args.args[0].root
        assert isinstance(login, ApiKeyLoginAccountParams)
        assert login.api_key == "test-key"
        assert client.provider_id == runtime_id


@pytest.mark.parametrize(
    ("ours", "codex", "default"),
    [
        # The model's own default, unless Codex's setting or ours says otherwise.
        (None, None, "high"),
        (None, "low", "low"),
        (CodexReasoningEffort.medium, "low", "medium"),
        # A level the model does not take is no default anyone can be shown.
        (CodexReasoningEffort.xhigh, None, None),
    ],
)
async def test_codex_reports_the_effort_a_turn_runs_at_by_default(
    codex_catalog: AsyncMock,
    ours: CodexReasoningEffort | None,
    codex: str | None,
    default: str | None,
) -> None:
    model = CodexModel.model_validate(
        {
            **codex_model("recommended").model_dump(by_alias=True),
            "supportedReasoningEfforts": [
                {"reasoningEffort": effort, "description": effort}
                for effort in ("low", "medium", "high")
            ],
        }
    )
    codex_catalog.request.side_effect = [
        ConfigReadResponse.model_validate(
            {"config": {"model_reasoning_effort": codex}, "origins": {}}
        ),
        ModelListResponse(data=[model]),
    ]
    host = Octomate()
    tentacle = CodexTentacle(
        host,
        config=CodexConfig(effort=ours),
        commands=Octomate().commands,
        projects=Octomate().projects,
        threads=Octomate().threads,
        files=Octomate().files,
        conversations=Octomate().conversations,
        deferred_actions=Octomate().deferred_actions,
        workspaces=Octomate().workspaces,
        users=Octomate().users,
        bearers=Octomate().bearers,
        auth=Octomate().auth,
        gateway_manager=Octomate().gateway,
    )

    await tentacle.discover_models()

    assert tentacle.model_meta["openai:recommended"].default_effort == default


async def test_codex_empty_catalog_fails_without_fabricating_models(
    codex_catalog: AsyncMock,
) -> None:
    codex_catalog.request.side_effect = [
        ConfigReadResponse.model_validate({"config": {}, "origins": {}}),
        ModelListResponse(data=[]),
    ]
    host = Octomate()
    tentacle = CodexTentacle(
        host,
        config=CodexConfig(),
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
    with pytest.raises(ValueError, match="no available models"):
        async with tentacle:
            pytest.fail("An empty catalog must not start successfully")
    assert tentacle.models == {}
    codex_catalog.close.assert_awaited_once()
    assert (
        tentacle.ink.pool.notification_readers.get(tentacle.ink.pool.core_client)
        is None
    )


async def test_deepseek_preserves_provider_pairs_and_native_effort_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset(turn_events())
    FakeDeepseekApi.results["models/catalog"] = OkResult(
        value={
            "default": {"provider": "second", "model": "future-model"},
            "groups": [
                {
                    "id": provider,
                    "name": provider,
                    "models": [
                        {
                            "id": "future-model",
                            "name": "Future",
                            "description": "Native description",
                            "reasoning": {
                                "efforts": [
                                    {"id": "low"},
                                    {"id": "max"},
                                    {"id": "plugin-effort"},
                                ]
                            },
                        }
                    ],
                }
                for provider in ("first", "second")
            ],
            "failures": [],
        }
    )
    host = host_with_conversations(conversations=FakeConversationManager())
    tentacle = DeepseekTentacle(
        host,
        auth=host.auth,
        config=DeepseekConfig(),
    )
    async with tentacle:
        assert set(tentacle.models) == {"first:future-model", "second:future-model"}
        assert tentacle.info.default_model == "second:future-model"
        assert tentacle.default_model == "second:future-model"
        assert tentacle.resolve_model() is None
        assert tentacle.model_meta["first:future-model"] == ModelMeta(
            "Native description", efforts=("low", "max", "plugin-effort")
        )
        assert all(
            route.meta.efforts == ("low", "max", "plugin-effort")
            for route in tentacle.routes
        )
        async with invocation_for(
            tentacle, conversation_address=KEY, thread_id=uuid7()
        ) as invocation:
            await tentacle.run(
                "hello",
                conversation_address=KEY,
                invocation=invocation,
                model="first:future-model",
                effort="plugin-effort",
            )

    [selected] = [
        payload
        for method, payload in FakeDeepseekApi.calls
        if method == "session/selectModel"
    ]
    assert selected == {
        "sessionId": "sess-1",
        "provider": "first",
        "model": "future-model",
        "reasoningEffort": "plugin-effort",
    }


async def test_deepseek_resolves_bare_models_before_starting_a_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset(turn_events())
    host = host_with_conversations(conversations=FakeConversationManager())
    agent = DeepseekTentacle(host, auth=host.auth, config=DeepseekConfig())
    async with agent:
        agent.set_model_catalog(
            {name: name for name in ("first:shared", "second:shared", "second:unique")},
            {"second:unique": ModelMeta("Unique", efforts=("high",))},
            default="first:shared",
        )
        async with invocation_for(
            agent, conversation_address=KEY, thread_id=uuid7()
        ) as invocation:
            with pytest.raises(ValueError, match="unambiguous provider"):
                await agent.run(
                    "hello",
                    conversation_address=KEY,
                    invocation=invocation,
                    model="shared",
                )
            assert not calls_of("session/create")
            await agent.run(
                "hello",
                conversation_address=KEY,
                invocation=invocation,
                model="unique",
                effort="high",
            )
    assert calls_of("session/selectModel") == [
        {
            "sessionId": "sess-1",
            "provider": "second",
            "model": "unique",
            "reasoningEffort": "high",
        }
    ]


@pytest.mark.parametrize(
    ("route", "auth"),
    [
        ("deepseek-official", "api_key"),
        ("deepseek-account", "subscription"),
        ("custom", None),
    ],
)
async def test_deepseek_host_metadata_follows_the_default_route(
    monkeypatch: pytest.MonkeyPatch, route: str, auth: str | None
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset()
    monkeypatch.setattr(
        FakeDeepseekApi,
        "provider_urls",
        {"deepseek-official": HttpUrl("https://runtime.example/anthropic")},
    )
    FakeDeepseekApi.results["models/catalog"] = OkResult(
        value={
            "default": {"provider": route, "model": "flash"},
            "groups": [
                {
                    "id": route,
                    "name": route,
                    "models": [{"id": "flash", "name": "Flash"}],
                }
            ],
            "failures": [],
        }
    )
    host = host_with_conversations(conversations=FakeConversationManager())
    agent = DeepseekTentacle(host, auth=host.auth, config=DeepseekConfig())
    detected = HostProvider(agent.id)
    host.providers.discovered[agent.id] = detected
    async with agent:
        assert detected.auth_type == auth
        assert detected.api_format == ("anthropic-messages" if auth else None)
        assert detected.base_url == FakeDeepseekApi.provider_urls.get(route)


async def test_deepseek_reports_catalog_failure_without_inventing_models(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset()
    FakeDeepseekApi.results["models/catalog"] = OkResult(
        value={
            "default": {"provider": "broken", "model": "unavailable"},
            "groups": [],
            "failures": [
                {"id": "broken", "name": "Broken", "message": "Credentials missing"}
            ],
        }
    )
    host = Octomate()
    tentacle = DeepseekTentacle(
        host,
        auth=host.auth,
        config=DeepseekConfig(),
    )
    with pytest.raises(ValueError, match="no available models"):
        async with tentacle:
            pytest.fail("An empty catalog must not start successfully")
    assert tentacle.models == {}
    assert "Credentials missing" in caplog.text


@pytest.fixture(params=["claude", "codex", "deepseek"])
def harness(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    codex_catalog: AsyncMock,
) -> AgentTentacle[Any, Any]:
    octomate = host_with_conversations(conversations=FakeConversationManager())
    if request.param == "claude":
        client = AsyncMock()
        client.get_server_info.return_value = {
            "account": {"apiProvider": "source"},
            "models": [
                {"value": name, "displayName": name}
                for name in ("included", "excluded")
            ],
        }
        client.__aenter__.return_value = client
        monkeypatch.setattr(
            claude_ink, "ClaudeSDKClient", MagicMock(return_value=client)
        )
        return ClaudeTentacle(
            octomate,
            auth=octomate.auth,
            config=ClaudeCodeConfig(),
            commands=octomate.commands,
            projects=octomate.projects,
            threads=octomate.threads,
            files=octomate.files,
            conversations=octomate.conversations,
            deferred_actions=octomate.deferred_actions,
            workspaces=octomate.workspaces,
            users=octomate.users,
            bearers=octomate.bearers,
            mcp=octomate.mcp,
        )
    if request.param == "codex":
        codex_catalog.request.side_effect = [
            ConfigReadResponse.model_validate(
                {
                    "config": {"model_provider": "source", "model": "excluded"},
                    "origins": {},
                }
            ),
            MethodNotFoundError(-32601, "modelProvider/list unavailable"),
            ModelListResponse(
                data=[codex_model("included"), codex_model("excluded", default=True)]
            ),
        ]
        return CodexTentacle(
            octomate,
            config=CodexConfig(),
            commands=octomate.commands,
            projects=octomate.projects,
            threads=octomate.threads,
            files=octomate.files,
            conversations=octomate.conversations,
            deferred_actions=octomate.deferred_actions,
            workspaces=octomate.workspaces,
            users=octomate.users,
            bearers=octomate.bearers,
            auth=octomate.auth,
            gateway_manager=octomate.gateway,
        )
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset()
    FakeDeepseekApi.results["models/catalog"] = OkResult(
        value={
            "default": {"provider": "source", "model": "excluded"},
            "groups": [
                {
                    "id": "source",
                    "name": "Source",
                    "models": [
                        {"id": name, "name": name} for name in ("included", "excluded")
                    ],
                }
            ],
            "failures": [],
        }
    )
    return DeepseekTentacle(
        octomate,
        auth=octomate.auth,
        config=DeepseekConfig(),
    )


async def test_harness_catalogs_expose_all_models_and_native_defaults(
    harness: AgentTentacle[Any, Any],
) -> None:
    tentacle = harness
    assert tentacle.routes == []
    assert tentacle.default_model is None
    assert tentacle.resolve_model() is None
    with pytest.raises(ValueError, match="no available model catalog"):
        tentacle.resolve_model("source:included")
    tentacle.octomate.providers.discovered[tentacle.id] = HostProvider(
        tentacle.config.type
    )
    async with tentacle:
        names = ["source:included", "source:excluded"]
        assert list(tentacle.models) == names
        assert list(tentacle.model_meta) == names
        assert [route.model for route in tentacle.routes] == names
        assert tentacle.routes is tentacle.routes
        assert tentacle.default_model == (
            None if tentacle.id == "claude" else "source:excluded"
        )
        assert tentacle.resolve_model() is None
        tentacle.octomate.connect(tentacle)
        assert (
            tentacle.octomate.invocations.options(tentacle)["agent_provider"]
            == "source"
        )
        assert "model" not in tentacle.octomate.users.defaults["agents"][tentacle.id]
        assert tentacle.resolve_model("included") == "source:included"
        assert tentacle.resolve_model("source:excluded") == "source:excluded"
        with pytest.raises(ValueError, match="does not serve model"):
            tentacle.resolve_model("missing")
        channel = FastapiTentacle(
            "console",
            tentacle.octomate,
            config=FastapiChannelConfig(agents=[tentacle.id]),
        )
        assert [route.model for route in channel.routable_agents()] == [None, *names]
    assert tentacle.routes == []


async def test_inkling_uses_the_shared_agent_lifecycle() -> None:
    host = Octomate()
    tentacle = InklingTentacle(
        "inkling",
        host,
        auth=host.auth,
        config=inkling_config("test"),
        models={"test": TestModel()},
    )
    async with tentacle as entered:
        assert entered is tentacle
        assert tentacle.default_model == "test"
        assert tentacle.resolve_model() == "test"
        routes = tentacle.routes
        assert len(routes) == 1
        assert routes[0].meta == ModelMeta("test")
        assert tentacle.routes is routes
    assert tentacle.routes == []
