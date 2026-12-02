"""ZCode native fork operations over the existing habitat ACP transport."""

from pathlib import Path, PurePosixPath
from typing import ClassVar

import acp
from acp import schema
from acp.utils import request_model
from octomate_protocol.zcode_history import ForkRequest, ForkResult, NativeHistory
from pydantic import JsonValue

from octomate.config.acp import AcpProvider
from octomate.habitat import Habitat
from octomate.tentacles.acp.client import NativeAcpClient
from octomate.tentacles.acp.ink import AcpInk
from octomate.tentacles.acp.workspace import workspace


class ZcodeInk(AcpInk):
    """Keep runtime copies independent while shared managers own conversation lineage."""

    supports_session_fork: ClassVar[bool] = True
    provider: AcpProvider

    def __init__(self, provider: AcpProvider) -> None:
        self.provider = provider

    async def fork_session(
        self,
        session_id: str | None,
        *,
        cwd: Path | PurePosixPath,
        habitat: Habitat,
        env: dict[str, str] | None = None,
        history: NativeHistory | None = None,
        entity_id: str | None = None,
    ) -> str:
        """Send native records as bytes inside the owner habitat, never client paths."""
        if session_id is None or env is None or not env.get("ZCODE_STORAGE_DIR"):
            raise ValueError(
                "ZCode fork requires a session and its owner's configuration volume"
            )

        async def handle(
            method: str, params: JsonValue | None, notification: bool
        ) -> JsonValue | None:
            if notification:
                return None
            raise acp.RequestError.method_not_found(method)

        async with workspace(
            habitat, str(cwd), state_paths=(Path(env["HOME"]),)
        ) as scoped:
            if scoped is None:
                raise ValueError("ZCode fork requires an SRT workspace")
            async with NativeAcpClient.connect(
                self.provider,
                handle,
                schema.InitializeRequest(protocol_version=acp.PROTOCOL_VERSION),
                habitat=scoped.habitat,
                cwd=str(cwd),
                env=env,
            ) as client:
                result = await request_model(
                    client.connection,
                    "_zcode/fork",
                    ForkRequest(
                        session_id=session_id,
                        cwd=str(cwd),
                        history=history,
                        entity_id=entity_id,
                    ),
                    ForkResult,
                )
                if result.session_id == session_id:
                    raise ValueError("ZCode fork returned the source session")
                return result.session_id
