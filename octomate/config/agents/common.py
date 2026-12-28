"""Shared agent configuration and routing metadata."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Annotated, ClassVar

from pydantic import AfterValidator, BaseModel, Field, HttpUrl

from octomate.config.habitat import HabitatMode, HabitatName
from octomate.config.providers import (
    AnthropicProviderConfig,
    ApiKeyAuth,
    OpenAIProviderConfig,
    ProviderConfig,
)
from octomate.types.providers import AgentProbeResult, ProbeStatus
from octomate.types.volumes import ProtectedPath

# A filesystem path from config, with `~` meaning what the person writing it meant:
# pydantic keeps `~/...` literal, and `Path("~/x").resolve()` yields `<cwd>/~/x` rather
# than a home directory — a root like that matches nothing and quietly stops a session
# being ingested.
type ConfigPath = Annotated[Path, AfterValidator(Path.expanduser)]

type ProtectedPaths = Annotated[
    tuple[ProtectedPath, ...],
    Field(
        description="Paths relative to the managed home that SRT protects from reads "
        "and writes across connected agents. A supplied list replaces this agent's defaults."
    ),
]


def public_host_url(value: str | None) -> HttpUrl | None:
    """Host overrides can embed credentials even in the URL path."""
    if not value:
        return None
    try:
        url = HttpUrl(value)
    except ValueError:
        return None
    path = (url.path or "").rstrip("/")
    if not url.host or path not in {"", "/v1", "/anthropic", "/backend-api/codex"}:
        return None
    return HttpUrl.build(
        scheme=url.scheme, host=url.host, port=url.port, path=path.lstrip("/")
    )


def probe_cli(
    binary: Path,
    *args: str,
    login_status: bool = True,
    env: dict[str, str] | None = None,
) -> tuple[ProbeStatus, bytes]:
    if not binary.is_file() or not os.access(binary, os.X_OK):
        return "unavailable", b""
    try:
        status = subprocess.run(
            [binary, *args],
            env={**os.environ, **env} if env else None,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        return "check failed", b""
    match status.returncode:
        case 0:
            return "credentials detected", status.stdout or status.stderr
        case 1 if login_status:
            return "signed out", b""
        case _:
            return "check failed", b""


class AgentHabitatConfig(BaseModel, extra="forbid"):
    """An agent's selection of a named habitat and execution mode."""

    name: HabitatName = Field(default="native", description="Configured habitat name.")
    mode: HabitatMode | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Execution mode for this agent. Omit to use the first compatible mode in the habitat's preference order.",
    )


class AgentConfig(BaseModel):
    """What every agent tentacle's config block declares, whichever runtime it
    drives: the agent reads the same way everywhere — declared and enabled, or
    absent — and carries its own half of the gateway switch."""

    singleton: ClassVar[bool] = (
        True  # Must appear once under its own type as tentacle ID.
    )

    type: str
    habitat: AgentHabitatConfig = Field(
        default_factory=AgentHabitatConfig,
        description="Habitat and mode for driven runs. Agents selecting the same name share one runtime per user.",
    )
    permission_mode: str | None = Field(
        default=None,
        frozen=True,
        description="Default permission mode for this agent. None keeps the mode reported by the agent.",
    )
    protected_paths: ProtectedPaths = ()
    icon_url: str | None = Field(
        default=None,
        description="Browser-loadable icon URL or absolute URL path. Null uses the "
        "tentacle's default icon; an empty string uses its text name instead.",
    )

    enabled: bool = Field(
        default=True,
        description="Whether to register the tentacle when its config block exists.",
    )
    host_provider: bool = Field(
        default=False,
        description="Probe this agent's host CLI at startup and list detected credentials "
        "as `octomate-<tentacle-id>`. Agents without a host probe add no provider.",
    )
    host_profile: Annotated[ConfigPath, AfterValidator(Path.absolute)] | None = Field(
        default=None,
        description="Override the host CLI's profile directory. Expands ~ and takes precedence over the harness environment.",
    )
    gateway: bool = Field(
        default=True,
        description="Whether this agent's driven turns offer the gateway spells — "
        "routing, and binding a thread to a project. Off, no channel connection can "
        "switch them on for it.",
    )

    @property
    def profile_path(self) -> Path | None:
        """Directory used for host discovery and local Desktop runs."""
        return self.host_profile

    @property
    def model_providers(self) -> tuple[str, ...] | None:
        return None

    def validate_provider(self, provider: ProviderConfig, mode: HabitatMode) -> None:
        if not isinstance(provider.auth, ApiKeyAuth):
            raise ValueError(
                f"{self.type} provider {provider.name!r} requires an API key"
            )
        if (
            not isinstance(provider, (OpenAIProviderConfig, AnthropicProviderConfig))
            or provider.base_url is None
        ):
            return
        url = HttpUrl(provider.base_url)
        if mode == "hosted" and url.scheme != "https":
            raise ValueError(f"{self.type} hosted providers require HTTPS")
        if (
            url.username
            or url.password
            or url.query is not None
            or url.fragment is not None
        ):
            raise ValueError(
                f"{self.type} provider URL cannot contain credentials, query parameters or a fragment"
            )

    def probe_host_provider(self) -> AgentProbeResult:
        """Check for local credentials without starting a model request."""
        return AgentProbeResult("unavailable")
