"""Shared provider metadata and host discovery results."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import HttpUrl
from pydantic_ai.providers.gateway import APIFlavor

type ProviderAuthType = Literal["api_key", "oauth", "subscription"]
type ApiFormat = APIFlavor | Literal["anthropic-messages", "gemini-generate-content"]


@dataclass
class HostProvider:
    """Public metadata from a successful CLI probe or adapter handshake."""

    name: str
    api_format: ApiFormat | None = None
    auth_type: ProviderAuthType | None = None
    base_url: HttpUrl | None = None


type ProbeStatus = Literal[
    "unavailable", "unconfigured", "signed out", "check failed", "credentials detected"
]


@dataclass(frozen=True)
class AgentProbeResult:
    status: ProbeStatus
    provider: HostProvider | None = None
