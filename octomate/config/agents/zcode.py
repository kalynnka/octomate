"""Connect an explicitly installed ZCode runtime through SRT."""

from pathlib import Path
from typing import ClassVar, Literal, Self

from octomate_protocol.config import HabitatType
from pydantic import Field, SecretStr, model_validator

from octomate.config.agents.common import AgentConfig


class ZcodeConfig(AgentConfig):
    """ZCode's app-server is driven through the ACP bridge.

    Catalog discovery runs on the host. Driven sessions run entirely inside SRT;
    provision their credentials separately in the owner's configuration volume.
    """

    type: Literal["zcode"] = "zcode"
    habitat_types: ClassVar[tuple[HabitatType, ...]] = (HabitatType.workspace,)

    command: str = Field(
        min_length=1,
        description="Installed ZCode executable, or Node.js with args pointing to zcode.cjs. Nothing is installed automatically.",
    )
    args: list[str] = Field(
        default_factory=list,
        description="Arguments before app-server, passed without a shell.",
    )
    builtin_config: Path | None = Field(
        default=None,
        description="Absolute path to the runtime's builtin provider configuration; required for Coding Plan accounts.",
    )
    account: Literal["bigmodel", "zai"] | None = Field(
        default=None,
        description="Existing individual Coding Plan login to use; None uses personal providers.",
    )
    env: dict[str, SecretStr] = Field(
        default_factory=dict,
        description="Runtime environment overrides, including explicit credential file locations accessible inside SRT.",
    )

    permission_mode: Literal["build", "edit", "guarded", "yolo"] | None = Field(
        default=None,
        description="Default ZCode tool permission policy; Plan is a separate execution setting. None preserves the runtime's default.",
    )
    approval_timeout: float | None = Field(
        default=3600.0,
        gt=0,
        description="Seconds to wait for an ACP permission or form answer; None waits indefinitely.",
    )

    @model_validator(mode="after")
    def validate_runtime(self) -> Self:
        if not self.command.strip():
            raise ValueError("ZCode requires a non-empty runtime command")
        if self.account is not None and self.builtin_config is None:
            raise ValueError("ZCode Coding Plan accounts require builtin_config")
        if self.builtin_config is not None and not self.builtin_config.is_absolute():
            raise ValueError("ZCode builtin_config must be an absolute path")
        return self
