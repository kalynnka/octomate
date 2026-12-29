"""Model construction from config: the registry that builds pydantic-ai models and
providers from `ProvidersConfig`, and the httpx log filter scoped to their hosts."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

from httpx2 import URL
from pydantic import BaseModel, Field, HttpUrl, SecretStr, field_validator
from pydantic_ai.models import parse_model_id
from pydantic_ai.settings import merge_model_settings

from octomate.config import (
    AnthropicProviderConfig,
    ApiKeyAuth,
    BedrockProviderConfig,
    DeepSeekProviderConfig,
    GeminiProviderConfig,
    ModelConfig,
    OpenAIProviderConfig,
    ProviderAuth,
    ProvidersConfig,
    VertexProviderConfig,
)
from octomate.config.agents import AgentConfig
from octomate.config.providers import ProviderConfig
from octomate.inference.base import Model, Provider
from octomate.types.model import ModelCatalog
from octomate.types.providers import (
    AgentProbeResult,
    ApiFormat,
    HostProvider,
    ProviderAuthType,
)
from octomate.utils import require_extra_deps

if TYPE_CHECKING:
    from pydantic_ai.models.test import TestModel

    from octomate.tentacles.agent import AgentTentacle


class ProviderOption(BaseModel):
    """Public provider settings without credentials or URL parameters."""

    name: str
    agent_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    display_name: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    type: str
    api_format: ApiFormat | None = None
    source: Literal["operator", "personal"]
    description: str | None = None
    auth_type: ProviderAuthType | None
    base_url: str | None

    @field_validator("base_url")
    @classmethod
    def public_base_url(cls, value: str | None) -> str | None:
        if not value:
            return None
        return str(URL(value).copy_with(userinfo=b"", query=None, fragment=None))


async def probe_host_agents(
    agents: dict[str, AgentConfig],
) -> dict[str, AgentProbeResult]:
    async with asyncio.TaskGroup() as group:
        tasks = {
            name: group.create_task(asyncio.to_thread(config.probe_host_provider))
            for name, config in agents.items()
        }
    return {name: task.result() for name, task in tasks.items()}


def provider_api_key(auth: ProviderAuth | None) -> SecretStr | None:
    if auth is None:
        return None
    if isinstance(auth, ApiKeyAuth):
        return auth.key
    raise ValueError(f"OpenAI {auth.type} OAuth execution is not supported yet")


def present(**pairs: SecretStr | str | object | None) -> dict[str, Any]:
    """Build provider kwargs: drop None values (so each provider's own env-var
    fallback still applies per field — an unset api_key falls back to
    OPENAI_API_KEY, an unset region to AWS_DEFAULT_REGION) and unwrap any
    SecretStr to its plain value."""
    return {
        key: value.get_secret_value() if isinstance(value, SecretStr) else value
        for key, value in pairs.items()
        if value is not None
    }


EMPTY_CATALOG = ModelCatalog({})


class ProviderRegistry:
    """Builds pydantic-ai `Model`s from a `ModelConfig` using credentials in
    `ProvidersConfig`, falling back to each provider's native env vars for any
    unset field. One pydantic-ai `Provider` (and its SDK client) is constructed
    per provider key and reused across models."""

    def __init__(self, config: ProvidersConfig) -> None:
        self.config = config
        self.configured_models = {
            entry.name: ModelCatalog(
                models={
                    f"{entry.name}:{name}": meta for name, meta in entry.models.items()
                },
                requires_model=True,
                default_model=f"{entry.name}:{entry.default_model}",
                namespace=entry.name,
            )
            for entry in config
            if entry.models
        }
        # A launcher may already have probed agents while choosing startup defaults.
        self.startup_probes: dict[str, AgentProbeResult] = {}
        self.discovered: dict[str, HostProvider] = {}
        self.providers: dict[str, Provider[Any]] = {}
        # Hosts of the built providers' base URLs, kept in step with `providers`;
        # the allowlist behind `ProviderHttpLogFilter` for httpx's LLM request logs.
        self.provider_hosts: set[str] = set()

    def register_models(self, agent_id: str, catalog: ModelCatalog) -> HostProvider:
        """Replace SDK discovery without implying the host login is shared."""
        provider = self.discovered.setdefault(agent_id, HostProvider())
        provider.catalog = catalog
        return provider

    def models(self, agent_id: str, *, provider: str | None = None) -> ModelCatalog:
        """Use the selected provider's explicit list or the agent's SDK discovery."""
        if provider is not None:
            self.resolve(provider, configured_only=True)
            if provider in self.configured_models:
                return self.configured_models[provider]
        if detected := self.discovered.get(agent_id):
            return detected.catalog
        return EMPTY_CATALOG

    def host_provider(self, agent_id: str) -> HostProvider | None:
        """Return the host provider only when it is available to users."""
        provider = self.discovered.get(agent_id)
        return provider if provider and provider.available else None

    @property
    def host_providers(self) -> dict[str, str]:
        """Include both startup probes and later ACP handshakes."""
        return {
            agent_id: f"octomate-{agent_id}"
            for agent_id, provider in self.discovered.items()
            if provider.available
        }

    async def discover_host_providers(
        self, agents: dict[str, AgentTentacle[Any, Any]]
    ) -> None:
        """Keep stable host keys separate from the names reported by live catalogs."""
        configured = {entry.name for entry in self.config}
        results: dict[str, AgentProbeResult] = {}
        pending: dict[str, AgentConfig] = {}
        for agent_id, agent in agents.items():
            name = f"octomate-{agent_id}"
            if name in configured:
                raise ValueError(f"Provider name {name!r} is reserved for the host")
            if not agent.config.host_provider:
                continue
            if agent_id in self.startup_probes:
                results[agent_id] = self.startup_probes[agent_id]
            else:
                pending[agent_id] = agent.config
        self.startup_probes = {}
        if pending:
            results.update(await probe_host_agents(pending))
        discovered = {
            agent_id: replace(result.provider, available=True)
            for agent_id, result in results.items()
            if result.status == "credentials detected" and result.provider is not None
        }
        # Inkling can register models before the startup credential probe.
        for agent_id, previous in self.discovered.items():
            if agent_id not in agents or not previous.catalog.models:
                continue
            provider = discovered.setdefault(agent_id, HostProvider(previous.name))
            provider.catalog = previous.catalog
        self.discovered = discovered

    def resolve(self, name: str, *, configured_only: bool = False) -> ProviderConfig:
        """Look up a configured name before interpreting a built-in model prefix."""
        for entry in self.config:
            if entry.name == name:
                return entry
        if configured_only:
            raise ValueError(f"Unknown provider {name!r}")
        match name:
            case "openai" | "openai-chat":
                default = OpenAIProviderConfig()
            case "anthropic":
                return AnthropicProviderConfig()
            case "deepseek":
                return DeepSeekProviderConfig()
            case "bedrock":
                return BedrockProviderConfig()
            case "google":
                default = GeminiProviderConfig()
            case "google-cloud":
                default = VertexProviderConfig()
            case _:
                raise ValueError(f"unsupported model provider {name!r}")

        # Legacy model prefixes can share an endpoint with another provider name.
        for entry in self.config:
            if entry.name != default.name:
                continue
            if isinstance(entry, type(default)):
                return entry
            # Another API owns the canonical cache key. Keep the alias independent.
            if name == "openai-chat":
                return OpenAIProviderConfig(name=name, type="openai-chat")
            return default.model_copy(update={"name": name})
        return default

    def get(self, name: str | None) -> Provider[Any] | None:
        """Return a configured provider, leaving unassigned credentials to the agent."""
        if name is None:
            return None
        return self.build_provider(self.resolve(name, configured_only=True))

    def build_model(self, model: ModelConfig) -> Model[Any] | TestModel:
        provider_name = model.provider
        if provider_name is None:
            if model.name == "test":
                from pydantic_ai.models.test import TestModel

                return TestModel(settings=model.settings)
            raise ValueError(
                f"unsupported model without provider prefix {model.name!r}"
            )
        cfg = self.resolve(provider_name)
        provider = self.build_provider(cfg)
        _, model_name = parse_model_id(model.name)
        # Provider defaults are the base; the per-model `settings` overrides them.
        defaults = (
            cfg.settings
            if isinstance(
                cfg,
                OpenAIProviderConfig | AnthropicProviderConfig | BedrockProviderConfig,
            )
            else None
        )
        merged = merge_model_settings(defaults, model.settings)
        api_format = provider.api_format
        if provider_name == "openai-chat" and cfg.name != provider_name:
            # The legacy chat prefix can reuse the default OpenAI connection.
            api_format = "openai-chat"
        with require_extra_deps("inkling", f"Model provider {provider_name!r}"):
            match api_format:
                case "openai-responses" | "responses":
                    from octomate.inference.openai import OpenAIResponsesModel

                    return OpenAIResponsesModel(
                        model_name, provider=provider, settings=merged
                    )
                case "openai-chat" | "chat":
                    from octomate.inference.openai import OpenAIChatModel

                    return OpenAIChatModel(
                        model_name, provider=provider, settings=merged
                    )
                case "gemini-generate-content":
                    from octomate.inference.google import GoogleModel

                    return GoogleModel(model_name, provider=provider, settings=merged)
                case "anthropic-messages":
                    from octomate.inference.anthropic import AnthropicModel

                    return AnthropicModel(
                        model_name, provider=provider, settings=merged
                    )
                case "converse":
                    from octomate.inference.bedrock import BedrockConverseModel

                    return BedrockConverseModel(
                        model_name, provider=provider, settings=merged
                    )
        raise ValueError(f"unsupported model provider {provider_name!r}")

    def build_provider(self, provider: str | ProviderConfig) -> Provider[Any]:
        cfg = self.resolve(provider) if isinstance(provider, str) else provider
        if cfg.name in self.providers:
            return self.providers[cfg.name]

        instance: Provider[Any]
        with require_extra_deps("inkling", f"Model provider {cfg.name!r}"):
            match cfg:
                case OpenAIProviderConfig(auth=ApiKeyAuth() as auth):
                    from octomate.inference.openai import (
                        OpenAICompatibleProvider,
                        OpenAIProvider,
                    )

                    instance = OpenAICompatibleProvider(
                        name=cfg.name,
                        base_url=str(
                            HttpUrl(cfg.base_url or "https://api.openai.com/v1")
                        ),
                        api_key=auth.key.get_secret_value(),
                        profile=OpenAIProvider.model_profile,
                    )
                case OpenAIProviderConfig():
                    from octomate.inference.openai import OpenAIProvider

                    instance = OpenAIProvider(
                        **present(
                            api_key=provider_api_key(cfg.auth), base_url=cfg.base_url
                        )
                    )
                case DeepSeekProviderConfig():
                    from octomate.inference.openai import DeepSeekProvider

                    instance = DeepSeekProvider(
                        **present(api_key=provider_api_key(cfg.auth))
                    )
                case GeminiProviderConfig():
                    from octomate.inference.google import GoogleProvider

                    instance = GoogleProvider(
                        **present(api_key=provider_api_key(cfg.auth))
                    )
                case VertexProviderConfig():
                    from octomate.inference.google import GoogleCloudProvider

                    credentials = None
                    if cfg.credentials_file is not None:
                        # Imported here: only the service-account path needs it.
                        from google.oauth2 import service_account

                        credentials = (
                            service_account.Credentials.from_service_account_file(
                                cfg.credentials_file
                            )
                        )
                    instance = GoogleCloudProvider(
                        **present(
                            project=cfg.project,
                            location=cfg.location,
                            credentials=credentials,
                        ),
                    )
                case AnthropicProviderConfig(auth=ApiKeyAuth() as auth):
                    from octomate.inference.anthropic import AnthropicProvider

                    # Never send a named key to the host CLI's ANTHROPIC_BASE_URL.
                    instance = AnthropicProvider(
                        api_key=auth.key,
                        base_url=cfg.base_url or "https://api.anthropic.com",
                    )
                case AnthropicProviderConfig():
                    from octomate.inference.anthropic import AnthropicProvider

                    instance = AnthropicProvider(**present(base_url=cfg.base_url))
                case BedrockProviderConfig():
                    from octomate.inference.bedrock import BedrockProvider

                    instance = BedrockProvider(
                        **present(
                            region_name=cfg.region_name,
                            aws_access_key_id=cfg.aws_access_key_id,
                            aws_secret_access_key=cfg.aws_secret_access_key,
                            aws_session_token=cfg.aws_session_token,
                            profile_name=cfg.profile_name,
                            api_key=provider_api_key(cfg.auth),
                        )
                    )

        instance.key = cfg.name
        instance.api_format = cfg.api_format
        instance.models = MappingProxyType(cfg.models.copy())
        instance.default_model = cfg.default_model
        self.providers[instance.key] = instance
        if host := urlsplit(instance.base_url).hostname:
            self.provider_hosts.add(host)
        return instance


class ProviderHttpLogFilter(logging.Filter):
    """Keep httpx's INFO request logs only for LLM-provider calls, so their
    round-trips stay visible while other httpx traffic (e.g. Lark cardkit
    streaming PUTs) is dropped. Warnings and errors always pass. httpx logs each
    request as `HTTP Request: <method> <url> "..."`, so the URL is the second
    positional arg; its host is matched against the built providers'."""

    def __init__(self, registry: ProviderRegistry) -> None:
        super().__init__()
        self.registry = registry

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.WARNING:
            return True
        args = record.args
        url = args[1] if isinstance(args, tuple) and len(args) >= 2 else None
        return getattr(url, "host", None) in self.registry.provider_hosts
