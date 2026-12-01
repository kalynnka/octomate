"""ZCode identity and SRT execution policy over the shared ACP runner."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, ClassVar

from octomate.config.acp import AcpAgentConfig, AcpProvider
from octomate.config.agents.zcode import ZcodeConfig
from octomate.tentacles.acp.base import AcpAgentTentacle

if TYPE_CHECKING:
    from octomate.base import Octomate
    from octomate.managers.auth import AuthManager
    from octomate.managers.habitat import HabitatManager


class ZcodeTentacle(AcpAgentTentacle):
    """Run an installed ZCode app-server inside the selected SRT workspace."""

    type: ClassVar[str] = "zcode"
    description: str = "ZCode coding agent running inside SRT."

    def __init__(
        self,
        id: str,
        octomate: Octomate,
        *,
        config: ZcodeConfig,
        auth: AuthManager | None,
        habitats: HabitatManager,
    ) -> None:
        arguments = [
            "-c",
            "from octomate_cli.main import app; app()",
            "zcode",
            "acp",
            "--command",
            config.command,
        ]
        for argument in config.args:
            arguments.append(f"--arg={argument}")
        if config.builtin_config is not None:
            arguments.extend(["--builtin-config", str(config.builtin_config)])
        if config.account is not None:
            arguments.extend(["--account", config.account])
        super().__init__(
            id,
            octomate,
            auth=auth,
            habitats=habitats,
            config=AcpAgentConfig(
                habitat=config.habitat,
                icon_url=config.icon_url,
                enabled=config.enabled,
                gateway=config.gateway,
                permission_mode=config.permission_mode,
                approval_timeout=config.approval_timeout,
                provider=AcpProvider(
                    command=sys.executable,
                    args=arguments,
                    env=config.env,
                    execution="habitat",
                ),
            ),
        )
