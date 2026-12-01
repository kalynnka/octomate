"""Run the complete ZCode ACP process inside a scoped SRT habitat."""

import asyncio
import sys
from pathlib import Path

import acp
from acp import schema
from acp.utils import request_model
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import OctomateConfig, ZcodeConfig
from octomate.habitat.srt import SrtHabitat
from octomate.schemas.thread import ThreadKey
from octomate.tentacles.acp.client import AcpProvider, NativeAcpClient
from octomate.tentacles.acp.workspace import workspace
from octomate.tentacles.zcode import ZcodeTentacle
from tests.agent.zcode.test_tentacle import zcode_config as zcode_config
from tests.cli.zcode.test_adapter import Client
from tests.cli.zcode.test_adapter import initialize as initialize
from tests.cli.zcode.test_adapter import provider as provider
from tests.support.invocations import invocation_for
from tests.support.users import a_user, auth_config

REPO = Path(__file__).resolve().parents[3]


async def test_adapter_process_cannot_read_sibling_and_keeps_session_state(
    habitat: SrtHabitat,
    provider: AcpProvider,
    initialize: schema.InitializeRequest,
    tmp_path: Path,
) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    config = tmp_path / "session-state"
    config.mkdir()
    forbidden = tmp_path / "another-volume"
    forbidden.write_text("PRIVATE_SIBLING_CANARY")
    habitat.config.read_paths.extend(
        [
            REPO / "cli",
            REPO / "protocol",
            REPO / "tests/cli/zcode/fixtures",
            Path(sys.base_prefix).parent,
        ]
    )
    provider.execution = "habitat"
    provider.env["ZCODE_TEST_ROOT"] = SecretStr(str(config))
    provider.env["ZCODE_TEST_FORBIDDEN"] = SecretStr(str(forbidden))
    callbacks = Client()
    async with (
        asyncio.timeout(30),
        workspace(habitat, str(tree), state_paths=(config,)) as scoped,
    ):
        assert scoped is not None
        async with NativeAcpClient.connect(
            provider,
            callbacks.handle,
            initialize,
            habitat=scoped.habitat,
            cwd=str(tree),
        ) as client:
            session = await client.new_session(
                schema.NewSessionRequest(cwd=str(tree), mcp_servers=[])
            )
            result = await request_model(
                client.connection,
                "session/prompt",
                schema.PromptRequest(
                    session_id=session.session_id, prompt=[acp.text_block("isolation")]
                ),
                schema.PromptResponse,
            )
            assert result.stop_reason == "end_turn"
    async with workspace(habitat, str(tree), state_paths=(config,)) as scoped:
        assert scoped is not None
        async with NativeAcpClient.connect(
            provider,
            callbacks.handle,
            initialize,
            habitat=scoped.habitat,
            cwd=str(tree),
        ) as client:
            await request_model(
                client.connection,
                "session/resume",
                schema.ResumeSessionRequest(
                    session_id=session.session_id, cwd=str(tree), mcp_servers=[]
                ),
                schema.ResumeSessionResponse,
            )
    assert (config / "isolation-proof").read_text() == "denied"
    assert not habitat.processes


async def test_registered_zcode_runs_entire_provider_inside_srt(
    habitat: SrtHabitat,
    zcode_config: ZcodeConfig,
    tmp_path: Path,
    in_memory_engine: AsyncEngine,
) -> None:
    habitat.config.read_paths.extend(
        [
            REPO / "cli",
            REPO / "protocol",
            REPO / "tests/cli/zcode/fixtures",
            Path(sys.base_prefix).parent,
        ]
    )
    app = Octomate(
        config=OctomateConfig.model_validate(
            {
                "auth": auth_config(),
                "habitats": {"confined": habitat.config},
                "tentacles": {"zcode": zcode_config},
            }
        )
    )
    app.volumes.host_storage.root = tmp_path / "volumes"
    agent = app.connect(
        ZcodeTentacle(
            "zcode",
            app,
            config=zcode_config,
            auth=app.auth,
            habitats=app.habitats["confined"],
        )
    )
    user = await a_user("zcode-owner")
    sender = await app.users.native_profile(agent.id, user.username)
    assert sender is not None
    sender = await app.users.ensure_profile(agent.id, sender)
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id=agent.id,
            chat_type="thread",
            chat_id=str(user.id),
            channel_thread_id=uuid7().hex,
        )
    )
    forbidden = tmp_path / "another-user"
    forbidden.write_text("PRIVATE_SIBLING_CANARY")
    agent.config.provider.env["ZCODE_TEST_FORBIDDEN"] = SecretStr(str(forbidden))
    try:
        async with agent:
            assert agent.info.default_model == "personal/model"
            async with invocation_for(
                agent,
                conversation_address=thread.key.address(sender.channel_user_id),
                thread_id=thread.id,
                owner_id=sender.user_id,
            ) as invocation:
                assert "config" in invocation.workspace.volumes
                storage = invocation.habitat.path(
                    invocation.workspace.volumes["config"]
                )
                agent.config.provider.env["ZCODE_TEST_ROOT"] = SecretStr(str(storage))
                result = await agent.run(
                    "isolation",
                    invocation=invocation,
                    conversation_address=thread.key.address(sender.channel_user_id),
                    interactive=False,
                )
                assert result.output == "answer"
                assert (Path(storage) / "isolation-proof").read_text() == "denied"
    finally:
        await app.habitats["confined"].close()
