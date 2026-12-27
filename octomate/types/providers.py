"""Shared provider metadata and host discovery results."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from pydantic import HttpUrl
from pydantic_ai.providers.gateway import APIFlavor

from octomate.types.model import ModelMeta, ModelName

type ProviderAuthType = Literal["api_key", "oauth", "subscription"]
type ApiFormat = APIFlavor | Literal["anthropic-messages", "gemini-generate-content"]


@dataclass
class HostProvider:
    """Public metadata from a successful CLI probe or adapter handshake."""

    name: str
    api_format: ApiFormat | None = None
    auth_type: ProviderAuthType | None = None
    base_url: HttpUrl | None = None
    models: dict[ModelName, ModelMeta] = field(default_factory=dict)
    # Leave the choice to the SDK when discovery reports no default.
    default_model: ModelName | None = None

    def __post_init__(self) -> None:
        if self.default_model is not None and self.default_model not in self.models:
            raise ValueError("default_model must be one of the provider's models")


type ProbeStatus = Literal[
    "unavailable", "unconfigured", "signed out", "check failed", "credentials detected"
]


@dataclass(frozen=True)
class AgentProbeResult:
    status: ProbeStatus
    provider: HostProvider | None = None
