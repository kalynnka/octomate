"""The ZCode bridge streams callbacks and resumes state across VM restarts."""

import asyncio
import os
import shutil
from contextlib import AsyncExitStack
from pathlib import Path

import acp
import pytest
from acp import schema
from acp.utils import request_model
from pydantic import SecretStr
from uuid_utils.compat import uuid7

from octomate.config.acp import AcpProvider
from octomate.config.habitat import SbxHabitatConfig
from octomate.habitat.sbx import SbxHabitat
from octomate.tentacles.acp.client import NativeAcpClient
from tests.cli.zcode.test_adapter import Client
from tests.cli.zcode.test_adapter import initialize as initialize
from tests.integration.sbx import remove_sandbox


@pytest.mark.timeout(600)
async def test_callbacks_and_resume_after_vm_restart(
    tmp_path: Path,
    sbx_cleanup: AsyncExitStack,
    initialize: schema.InitializeRequest,
) -> None:
    image = os.environ.get("SBX_TEST_IMAGE")
    if not image:
        pytest.fail("Set SBX_TEST_IMAGE to the immutable SDK image reference")
    root = await asyncio.to_thread(tmp_path.resolve)
    config = root / "config"
    config.mkdir()
    tree = root / "workspace"
    tree.mkdir()
    server = root / "server.py"
    shutil.copyfile(Path(__file__).parents[2] / "cli/zcode/fixtures/server.py", server)
    habitat = SbxHabitat(
        config=SbxHabitatConfig(image=image),
        user_id=uuid7(),
        root=root,
        config_dir=config,
    )
    sbx_cleanup.push_async_callback(remove_sandbox, habitat)
    provider = AcpProvider(
        command="octomate",
        args=["zcode", "acp", "--command", "python", "--arg", str(server)],
        execution="habitat",
        env={
            "HOME": SecretStr(str(config)),
            "ZCODE_TEST_ROOT": SecretStr(str(config)),
        },
    )
    callbacks = Client()
    await habitat.prepare()
    assert await habitat.control("exec", habitat.id, "uname", "-s") == b"Linux\n"
    boot = await habitat.control(
        "exec", habitat.id, "cat", "/proc/sys/kernel/random/boot_id"
    )
    session_id = None
    for resume in (False, True):
        if resume:
            await habitat.stop()
            await habitat.prepare()
            assert boot != await habitat.control(
                "exec", habitat.id, "cat", "/proc/sys/kernel/random/boot_id"
            )
        async with NativeAcpClient.connect(
            provider,
            callbacks.handle,
            initialize,
            habitat=habitat,
            cwd=str(tree),
        ) as client:
            if session_id is None:
                session = await client.new_session(
                    schema.NewSessionRequest(cwd=str(tree), mcp_servers=[])
                )
                session_id = session.session_id
            else:
                await request_model(
                    client.connection,
                    "session/resume",
                    schema.ResumeSessionRequest(
                        session_id=session_id, cwd=str(tree), mcp_servers=[]
                    ),
                    schema.ResumeSessionResponse,
                )
            result = await request_model(
                client.connection,
                "session/prompt",
                schema.PromptRequest(
                    session_id=session_id, prompt=[acp.text_block("hello")]
                ),
                schema.PromptResponse,
            )
            assert result.stop_reason == "end_turn"
    assert len(callbacks.permissions) == 2
    assert len(callbacks.forms) == 2
    assert callbacks.tool_finished.is_set()
    chunks = [
        event.update.content.text
        for event in callbacks.notifications
        if isinstance(event.update, schema.AgentMessageChunk)
        and isinstance(event.update.content, schema.TextContentBlock)
    ]
    assert chunks == ["answer", "answer"]
