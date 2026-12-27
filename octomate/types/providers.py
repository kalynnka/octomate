"""Shared provider metadata and host discovery results."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

from pydantic import HttpUrl
from pydantic_ai.providers.gateway import APIFlavor

from octomate.types.model import ModelMeta, ModelName

type ProviderAuthType = Literal["api_key", "oauth", "subscription"]
type ApiFormat = APIFlavor | Literal["anthropic-messages", "gemini-generate-content"]


@dataclass
class HostProvider:
    """SDK model discovery and any host identity available to this agent."""

    name: str | None = None
    # Model discovery can identify the provider even when its login isn't shared.
    available: bool = field(default=False, kw_only=True)
    api_format: ApiFormat | None = None
    auth_type: ProviderAuthType | None = None
    base_url: HttpUrl | None = None
    models: Mapping[ModelName, ModelMeta] = field(default_factory=dict)
    # An SDK can report a configured default outside its advertised models.
    default_model: ModelName | None = None


type ProbeStatus = Literal[
    "unavailable", "unconfigured", "signed out", "check failed", "credentials detected"
]


@dataclass(frozen=True)
class AgentProbeResult:
    status: ProbeStatus
    provider: HostProvider | None = None
