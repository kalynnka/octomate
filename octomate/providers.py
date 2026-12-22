"""Model construction from config: the registry that builds pydantic-ai models and
providers from `ProvidersConfig`, and the httpx log filter scoped to their hosts."""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlsplit

from pydantic import SecretStr
from pydantic_ai.models import Model, parse_model_id
from pydantic_ai.providers import Provider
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
from octomate.config.providers import ProviderConfig
from octomate.utils import require_extra_deps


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


class ProviderRegistry:
    """Builds pydantic-ai `Model`s from a `ModelConfig` using credentials in
    `ProvidersConfig`, falling back to each provider's native env vars for any
    unset field. One pydantic-ai `Provider` (and its SDK client) is constructed
    per provider key and reused across models."""

    def __init__(self, config: ProvidersConfig) -> None:
        self.config = config
        self.providers: dict[str, Provider[Any]] = {}
        # Hosts of the built providers' base URLs, kept in step with `providers`;
        # the allowlist behind `ProviderHttpLogFilter` for httpx's LLM request logs.
        self.provider_hosts: set[str] = set()

    def resolve(self, name: str) -> ProviderConfig:
        """Look up a configured name before interpreting a built-in model prefix."""
        for entry in self.config.root:
            if entry.name == name:
                return entry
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
        for entry in self.config.root:
            if entry.name == default.name and isinstance(entry, type(default)):
                return entry
        return default

    def build_model(self, model: ModelConfig) -> Model:
        provider_name = model.provider
        if provider_name is None:
            if model.name == "test":
                from pydantic_ai.models.test import TestModel

                return TestModel(settings=model.settings)
            raise ValueError(
                f"unsupported model without provider prefix {model.name!r}"
            )
        cfg = self.resolve(provider_name)
        provider = self.providers.get(provider_name)
        if provider is None:
            provider = self.build_provider(cfg)
            self.providers[provider_name] = provider
            if host := urlsplit(provider.base_url).hostname:
                self.provider_hosts.add(host)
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
        with require_extra_deps("inkling", f"Model provider {provider_name!r}"):
            match cfg.type if cfg.name == provider_name else provider_name:
                case "openai":
                    from pydantic_ai.models.openai import OpenAIResponsesModel

                    return OpenAIResponsesModel(
                        model_name, provider=provider, settings=merged
                    )
                case "openai-chat" | "deepseek":
                    from pydantic_ai.models.openai import OpenAIChatModel

                    return OpenAIChatModel(
                        model_name, provider=provider, settings=merged
                    )
                case "gemini" | "vertex" | "google" | "google-cloud":
                    from pydantic_ai.models.google import GoogleModel

                    return GoogleModel(model_name, provider=provider, settings=merged)
                case "anthropic":
                    from pydantic_ai.models.anthropic import AnthropicModel

                    return AnthropicModel(
                        model_name, provider=provider, settings=merged
                    )
                case "bedrock":
                    from pydantic_ai.models.bedrock import BedrockConverseModel

                    return BedrockConverseModel(
                        model_name, provider=provider, settings=merged
                    )
        raise ValueError(f"unsupported model provider {provider_name!r}")

    def build_provider(self, provider: str | ProviderConfig) -> Provider[Any]:
        cfg = self.resolve(provider) if isinstance(provider, str) else provider
        with require_extra_deps("inkling", f"Model provider {cfg.name!r}"):
            match cfg:
                case OpenAIProviderConfig():
                    from pydantic_ai.providers.openai import OpenAIProvider

                    return OpenAIProvider(
                        **present(
                            api_key=provider_api_key(cfg.auth), base_url=cfg.base_url
                        )
                    )
                case DeepSeekProviderConfig():
                    from pydantic_ai.providers.deepseek import DeepSeekProvider

                    return DeepSeekProvider(
                        **present(api_key=provider_api_key(cfg.auth))
                    )
                case GeminiProviderConfig():
                    from pydantic_ai.providers.google import GoogleProvider

                    return GoogleProvider(**present(api_key=provider_api_key(cfg.auth)))
                case VertexProviderConfig():
                    from pydantic_ai.providers.google_cloud import GoogleCloudProvider

                    credentials = None
                    if cfg.credentials_file is not None:
                        # Imported here: only the service-account path needs it.
                        from google.oauth2 import service_account

                        credentials = (
                            service_account.Credentials.from_service_account_file(
                                cfg.credentials_file
                            )
                        )
                    return GoogleCloudProvider(
                        **present(
                            project=cfg.project,
                            location=cfg.location,
                            credentials=credentials,
                        ),
                    )
                case AnthropicProviderConfig():
                    from pydantic_ai.providers.anthropic import AnthropicProvider

                    return AnthropicProvider(
                        **present(
                            api_key=provider_api_key(cfg.auth), base_url=cfg.base_url
                        )
                    )
                case BedrockProviderConfig():
                    from pydantic_ai.providers.bedrock import BedrockProvider

                    return BedrockProvider(
                        **present(
                            region_name=cfg.region_name,
                            aws_access_key_id=cfg.aws_access_key_id,
                            aws_secret_access_key=cfg.aws_secret_access_key,
                            aws_session_token=cfg.aws_session_token,
                            profile_name=cfg.profile_name,
                            api_key=provider_api_key(cfg.auth),
                        )
                    )
        raise ValueError(f"unsupported model provider {cfg.name!r}")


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
