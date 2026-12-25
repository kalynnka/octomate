"""Configuration for serving ACP and connecting installed ACP harnesses."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from anyio import Path as AsyncPath
from pydantic import BaseModel, Field, PrivateAttr, SecretStr

from octomate.config.agents.common import AgentConfig
from octomate.config.habitat import HabitatMode
from octomate.config.providers import ProviderConfig
from octomate.types.providers import ApiFormat

if TYPE_CHECKING:
    from octomate.tentacles.acp.client import AcpProviderRoute


class AcpProvider(BaseModel):
    """An installed harness speaking ACP v1 over stdio on the server."""

    command: str = Field(
        min_length=1,
        description="Executable path or command on PATH; never installed automatically.",
    )
    args: list[str] = Field(
        default_factory=list,
        description="Arguments passed directly to the executable, without a shell.",
    )
    env: dict[str, SecretStr] = Field(
        default_factory=dict,
        description="Environment overrides added to the ACP SDK's inherited environment.",
    )
    auth_method: str | None = Field(
        default=None,
        description="Advertised ACP authentication method to invoke after initialization. "
        "Authenticate the harness on the server beforehand; interactive login is not relayed.",
    )

    _routes: dict[ApiFormat, AcpProviderRoute | None] = PrivateAttr(
        default_factory=dict
    )

    @property
    def routes(self) -> dict[ApiFormat, AcpProviderRoute | None]:
        """Discovered adapter routes by API format. None marks an ambiguous format."""
        return self._routes

    @routes.setter
    def routes(self, value: dict[ApiFormat, AcpProviderRoute | None]) -> None:
        self._routes = value

    @staticmethod
    async def resolve_workspace(
        cwd: str,
        additional_directories: list[str] | None = None,
    ) -> tuple[str, list[str] | None]:
        """Resolve absolute server paths, including symbolic-link aliases."""
        if any(
            not AsyncPath(path).is_absolute()
            for path in [cwd, *(additional_directories or [])]
        ):
            raise ValueError("ACP workspace paths must be absolute")
        return (
            str(await AsyncPath(cwd).resolve()),
            [str(await AsyncPath(path).resolve()) for path in additional_directories]
            if additional_directories is not None
            else None,
        )


class AcpChannelConfig(BaseModel, extra="forbid"):
    """Enable the single inbound ACP API under a deployment identity."""

    type: Literal["acp"] = "acp"
    enabled: bool = Field(
        default=True,
        description="Register the inbound ACP channel and mount its API routes.",
    )


class AcpAgentConfig(AgentConfig):
    """Connect an independently named outbound ACP harness.

    Each harness is an agent backend and mounts no routes, so several may coexist.
    Startup opens an unprompted provider session in a temporary directory to
    discover its model config options; the harness may retain that empty session.
    Workspace habitats confine delegated ACP filesystem and terminal operations;
    the provider process and any tools it executes directly remain on the host.
    """

    type: Literal["acp_agent"] = "acp_agent"  # ty: ignore[incompatible-mutable-override]

    gateway: bool = Field(
        default=True,
        description="Supply the active conversation's Octomate MCP to outbound runs. "
        "Requires HTTP MCP support; false omits Octomate tools.",
    )
    provider: AcpProvider = Field(
        description="Installed ACP harness to run as an agent.",
    )
    permission_mode: str | None = Field(
        default=None,
        description="Default mode id advertised by the ACP provider. None preserves "
        "the provider's mode; conversation selections override this default.",
    )
    approval_timeout: float | None = Field(
        default=3600.0,
        gt=0,
        description="Seconds to wait for an ACP permission or form answer before "
        "expiring its batch and cancelling the request. None waits indefinitely.",
    )

    def validate_provider(self, provider: ProviderConfig, mode: HabitatMode) -> None:
        if mode == "workspace":
            raise ValueError(
                "ACP provider overrides require native or hosted execution"
            )
        if provider.api_format not in self.provider.routes:
            raise ValueError(f"ACP adapter does not support {provider.api_format}")
        if self.provider.routes[provider.api_format] is None:
            raise ValueError(
                f"ACP adapter has multiple routes for {provider.api_format}. Use the adapter's own credentials."
            )
        super().validate_provider(provider, mode)
