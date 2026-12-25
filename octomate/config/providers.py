"""Credentials and default settings for each model provider."""

from __future__ import annotations

from typing import Annotated, ClassVar, Literal, Self

from pydantic import (
    AliasChoices,
    AliasGenerator,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    JsonValue,
    RootModel,
    SecretStr,
    model_validator,
)

from octomate.config.models import (
    AnthropicModelSettings,
    BedrockModelSettings,
    OpenAIModelSettings,
)
from octomate.types.providers import ApiFormat, ProviderAuthType

SECRET_ALIASES = {
    "key": "api_key",
    "access_token": "oauth_access_token",
    "refresh_token": "oauth_refresh_token",
    "id_token": "oauth_id_token",
}
AUTH_CONFIG = ConfigDict(
    extra="ignore",
    hide_input_in_errors=True,
    alias_generator=AliasGenerator(
        validation_alias=lambda name: (
            AliasChoices(name, SECRET_ALIASES[name]) if name in SECRET_ALIASES else name
        )
    ),
)


class ApiKeyAuth(BaseModel):
    """An API key for the configured endpoint."""

    model_config = AUTH_CONFIG

    method: ClassVar[ProviderAuthType] = "api_key"
    type: Literal["api_key"] = "api_key"
    key: SecretStr = Field(min_length=1, repr=False)


class OpenAIChatGPTOAuthConfig(BaseModel):
    """ChatGPT plan credentials tied to a registered OAuth client."""

    model_config = AUTH_CONFIG

    method: ClassVar[ProviderAuthType] = "oauth"
    type: Literal["chatgpt"] = "chatgpt"
    client_id: str = Field(min_length=1, repr=False)
    access_token: SecretStr = Field(min_length=1, repr=False)
    refresh_token: SecretStr = Field(min_length=1, repr=False)
    id_token: SecretStr | None = Field(default=None, min_length=1, repr=False)
    scope: str = Field(default="", repr=False)


class OpenAICodexOAuthConfig(BaseModel):
    """Codex subscription credentials tied to a ChatGPT account."""

    model_config = AUTH_CONFIG

    method: ClassVar[ProviderAuthType] = "oauth"
    type: Literal["codex"] = "codex"
    account_id: str = Field(min_length=1, repr=False)
    access_token: SecretStr = Field(min_length=1, repr=False)
    refresh_token: SecretStr = Field(min_length=1, repr=False)


type ProviderAuth = Annotated[
    ApiKeyAuth | OpenAIChatGPTOAuthConfig | OpenAICodexOAuthConfig,
    Field(discriminator="type"),
]
type ProviderName = Annotated[str, Field(min_length=1, pattern=r"^[^:\s]+$")]


class ProviderSettings(BaseModel, extra="ignore", hide_input_in_errors=True):
    """Group provider-level secret aliases with the selected authentication method."""

    description: str | None = Field(
        default=None,
        repr=False,
        description="Public description shown in the provider list.",
    )

    @model_validator(mode="before")
    @classmethod
    def collect_auth_secrets[T](cls, value: T) -> T | dict[str, JsonValue]:
        if not isinstance(value, dict):
            return value
        secrets = {key: value[key] for key in SECRET_ALIASES.values() if key in value}
        if not secrets:
            return value
        auth = value.get("auth")
        if "auth" not in value:
            if secrets.keys() - {"api_key"}:
                raise ValueError("OAuth tokens require auth.type")
            if secrets["api_key"] is None:
                return value
            auth = {"type": "api_key"}
        if not isinstance(auth, dict):
            return value
        entry: dict[str, JsonValue] = dict(value)
        entry["auth"] = {**secrets, **auth}
        return entry


class OpenAIProviderConfig(ProviderSettings):
    """OpenAI credentials, endpoint and default model settings."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    name: ProviderName = "openai"
    type: Literal["openai", "openai-chat"] = "openai"
    auth: ProviderAuth | None = Field(default=None, repr=False)
    base_url: str | None = Field(default=None, repr=False)
    settings: Annotated[OpenAIModelSettings, Field(repr=False)] = OpenAIModelSettings(
        openai_prompt_cache_retention="24h",
    )

    @property
    def api_format(self) -> ApiFormat:
        return "openai-chat" if self.type == "openai-chat" else "openai-responses"

    @model_validator(mode="after")
    def validate_auth(self) -> Self:
        if (
            self.type == "openai-chat"
            and self.auth is not None
            and not isinstance(self.auth, ApiKeyAuth)
        ):
            raise ValueError("OpenAI OAuth requires the Responses API")
        return self


class DeepSeekProviderConfig(ProviderSettings):
    """DeepSeek credentials."""

    api_format: ClassVar[ApiFormat] = "openai-chat"
    name: ProviderName = "deepseek"
    type: Literal["deepseek"] = "deepseek"
    auth: ApiKeyAuth | None = Field(default=None, repr=False)


class GeminiProviderConfig(ProviderSettings):
    """Gemini via the Google Developer API (AI Studio)."""

    api_format: ClassVar[ApiFormat] = "gemini-generate-content"
    name: ProviderName = "gemini"
    type: Literal["gemini"] = "gemini"
    auth: ApiKeyAuth | None = Field(default=None, repr=False)


class VertexProviderConfig(ProviderSettings):
    """Gemini via Vertex AI. `location` defaults to "global" (matching the prior
    GoogleProvider(location="global")); `credentials_file` is a service-account
    JSON path, and when omitted Application Default Credentials are used."""

    api_format: ClassVar[ApiFormat] = "gemini-generate-content"
    name: ProviderName = "vertex"
    type: Literal["vertex"] = "vertex"
    auth: None = Field(
        default=None,
        exclude=True,
        repr=False,
        description="Vertex uses credentials_file or Application Default Credentials.",
    )
    project: str | None = Field(default=None, repr=False)
    location: str | None = Field(default="global", repr=False)
    credentials_file: str | None = Field(default=None, repr=False)


class AnthropicProviderConfig(ProviderSettings):
    """Anthropic credentials, endpoint and default model settings."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    api_format: ClassVar[ApiFormat] = "anthropic-messages"
    name: ProviderName = "anthropic"
    type: Literal["anthropic"] = "anthropic"
    auth: ApiKeyAuth | None = Field(default=None, repr=False)
    base_url: str | None = Field(default=None, repr=False)
    settings: Annotated[AnthropicModelSettings, Field(repr=False)] = (
        AnthropicModelSettings(
            anthropic_cache_tool_definitions=True,
            anthropic_cache_instructions=True,
            anthropic_cache=True,
        )
    )


class BedrockProviderConfig(ProviderSettings):
    """AWS Bedrock credentials, region and default model settings."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    api_format: ClassVar[ApiFormat] = "converse"
    name: ProviderName = "bedrock"
    type: Literal["bedrock"] = "bedrock"
    auth: ApiKeyAuth | None = Field(default=None, repr=False)
    region_name: str | None = Field(default=None, repr=False)
    aws_access_key_id: SecretStr | None = Field(default=None, repr=False)
    aws_secret_access_key: SecretStr | None = Field(default=None, repr=False)
    aws_session_token: SecretStr | None = Field(default=None, repr=False)
    profile_name: str | None = Field(default=None, repr=False)
    settings: Annotated[BedrockModelSettings, Field(repr=False)] = BedrockModelSettings(
        bedrock_cache_tool_definitions=True,
        bedrock_cache_instructions=True,
        bedrock_cache_messages=True,
    )


type ProviderConfig = Annotated[
    OpenAIProviderConfig
    | AnthropicProviderConfig
    | DeepSeekProviderConfig
    | GeminiProviderConfig
    | VertexProviderConfig
    | BedrockProviderConfig,
    Field(discriminator="type"),
]


def validate_api_key_provider(provider: ProviderConfig, agent: str) -> None:
    if not isinstance(provider.auth, ApiKeyAuth):
        raise ValueError(f"{agent} provider {provider.name!r} requires an API key")
    if (
        not isinstance(provider, (OpenAIProviderConfig, AnthropicProviderConfig))
        or provider.base_url is None
    ):
        return
    url = HttpUrl(provider.base_url)
    if (
        url.username
        or url.password
        or url.query is not None
        or url.fragment is not None
    ):
        raise ValueError(
            f"{agent} provider URL cannot contain credentials, query parameters or a fragment"
        )


class ProvidersConfig(RootModel[list[ProviderConfig]], hide_input_in_errors=True):
    """Named provider overrides shared by all users of this deployment."""

    root: list[ProviderConfig] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def from_mapping[T](cls, value: T) -> T | list[dict[str, JsonValue]]:
        if not isinstance(value, dict):
            return value
        entries: list[dict[str, JsonValue]] = []
        for name, settings in value.items():
            if settings is None:
                continue
            if not isinstance(settings, dict):
                raise ValueError(f"Invalid provider {name!r}")
            entries.append({"name": name, "type": name, **settings})
        return entries

    @model_validator(mode="after")
    def unique_names(self) -> Self:
        names: set[str] = set()
        for entry in self.root:
            if entry.name in names:
                raise ValueError(f"Duplicate provider name {entry.name!r}")
            names.add(entry.name)
        return self
