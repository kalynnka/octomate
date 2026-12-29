"""Configuration for serving ACP and connecting installed ACP harnesses."""

from __future__ import annotations

import os
from pathlib import Path
from typing import ClassVar, Literal, Self

from anyio import Path as AsyncPath
from pydantic import BaseModel, Field, SecretStr, model_validator

from octomate.config.agents.common import AgentConfig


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
        description="Environment overrides shared by discovery and all execution modes, including hosted adapters.",
    )
    auth_method: str | None = Field(
        default=None,
        description="Advertised ACP authentication method to invoke after initialization. "
        "Authenticate the harness on the server beforehand; interactive login is not relayed.",
    )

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

    singleton: ClassVar[bool] = False
    type: Literal["acp_agent"] = "acp_agent"  # ty: ignore[incompatible-mutable-override]

    gateway: bool = Field(
        default=True,
        description="Supply the active conversation's Octomate MCP to outbound runs. "
        "Requires HTTP MCP support; false omits Octomate tools.",
    )
    provider: AcpProvider = Field(
        description="Installed ACP harness to run as an agent.",
    )
    host_profile_env: str = Field(
        default="HOME",
        pattern=r"^[A-Za-z_][A-Za-z0-9_]*$",
        description="Environment variable for the host profile. Defaults to the local user's HOME. "
        "Set the adapter's own directory variable to keep the habitat's private HOME.",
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

    @model_validator(mode="after")
    def validate_host_profile_env(self) -> Self:
        if self.host_provider and self.host_profile_env in self.provider.env:
            raise ValueError(
                f"provider.env.{self.host_profile_env} applies to all runs. "
                "Remove it and use host_profile for the local profile."
            )
        return self

    @property
    def profile_path(self) -> Path | None:
        if not self.host_provider:
            return None
        if self.host_profile is not None:
            return self.host_profile
        variable = self.host_profile_env
        directory = os.environ.get(variable)
        if directory:
            return Path(directory).expanduser().absolute()
        return Path.home() if variable == "HOME" else None
