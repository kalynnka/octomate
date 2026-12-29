"""Generic ACP v1 callbacks through real SRT, with no provider or LLM dependency."""

import json
from collections.abc import AsyncGenerator
from dataclasses import replace
from io import BytesIO
from pathlib import Path

import anyio
import pytest
from acp import schema
from fastapi import UploadFile
from pydantic import JsonValue, SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import AcpAgentConfig, OctomateConfig
from octomate.habitat.srt import SrtHabitat
from octomate.schemas.thread import ThreadKey
from octomate.tentacles.acp.base import AcpAgentTentacle
from octomate.tentacles.acp.client import AcpProvider
from octomate.tentacles.acp.workspace import AcpWorkspace, workspace
from tests.agent.acp.test_tentacle import custom_provider as custom_provider
from tests.habitat.agents.test_acp_workspace import (
    test_files_lines_and_missing_parents as test_files_lines_and_missing_parents,
)
from tests.habitat.agents.test_acp_workspace import (
    test_rejects_cross_session_outside_and_symlink_paths as test_rejects_cross_session_outside_and_symlink_paths,
)
from tests.habitat.agents.test_acp_workspace import (
    test_running_output_cancelled_wait_kill_and_cleanup as test_running_output_cancelled_wait_kill_and_cleanup,
)
from tests.habitat.agents.test_acp_workspace import (
    test_streaming_output_limit_retains_tail_without_stopping_command as test_streaming_output_limit_retains_tail_without_stopping_command,
)
from tests.habitat.agents.test_acp_workspace import (
    test_terminal_decodes_split_utf8_on_both_streams as test_terminal_decodes_split_utf8_on_both_streams,
)
from tests.habitat.agents.test_acp_workspace import (
    test_terminal_exit_environment_stderr_and_release as test_terminal_exit_environment_stderr_and_release,
)
from tests.habitat.agents.test_acp_workspace import (
    test_terminal_reports_signal_exit as test_terminal_reports_signal_exit,
)
from tests.habitat.agents.test_acp_workspace import (
    test_terminal_start_failure_preserves_diagnostic as test_terminal_start_failure_preserves_diagnostic,
)
from tests.habitat.agents.test_acp_workspace import (
    test_terminals_share_rpc_and_cancel_independently as test_terminals_share_rpc_and_cancel_independently,
)
from tests.support.invocations import invocation_for
from tests.support.users import a_user, auth_config

pytestmark = pytest.mark.timeout(60)


@pytest.fixture
async def client(habitat: SrtHabitat, tmp_path: Path) -> AsyncGenerator[AcpWorkspace]:
    root = tmp_path / "workspace"
    root.mkdir()
    async with workspace(habitat, str(root)) as client:
        assert client is not None
        client.session_id = str(uuid7())
        yield client
    assert isinstance(client.habitat, SrtHabitat)
    assert not client.habitat.processes


async def test_terminal_cannot_read_sibling_storage(client: AcpWorkspace) -> None:
    sibling = Path(client.cwd).parent / "secret"
    sibling.write_text("PRIVATE_SIBLING_CANARY")
    created = schema.CreateTerminalResponse.model_validate(
        await client.handle(
            "terminal/create",
            {
                "sessionId": client.session_id,
                "command": "/bin/cat",
                "args": [str(sibling)],
            },
        )
    )
    params: dict[str, JsonValue] = {
        "sessionId": client.session_id,
        "terminalId": created.terminal_id,
    }
    status = schema.WaitForTerminalExitResponse.model_validate(
        await client.handle("terminal/wait_for_exit", params)
    )
    assert status.exit_code != 0
    output = schema.TerminalOutputResponse.model_validate(
        await client.handle("terminal/output", params)
    )
    assert "PRIVATE_SIBLING_CANARY" not in output.output
    assert "Operation not permitted" in output.output


@pytest.mark.parametrize(
    "callback", ["fs/read_text_file", "fs/write_text_file", "terminal/create"]
)
@pytest.mark.parametrize("cold", [False, True], ids=["retained", "cold"])
async def test_independent_tentacle_negotiates_and_serves_callbacks(
    monkeypatch: pytest.MonkeyPatch,
    habitat: SrtHabitat,
    storage_root: Path,
    custom_provider: AcpProvider,
    tmp_path: Path,
    in_memory_engine: AsyncEngine,
    callback: str,
    cold: bool,
) -> None:
    monkeypatch.setattr(AcpAgentTentacle, "habitable", ("workspace",))
    app = Octomate(config=OctomateConfig(auth=auth_config()))
    app.volumes.host_storage.root = storage_root
    app.habitats.pools["native"] = replace(
        app.habitats.pool("native"), config=habitat.config
    )
    # Make the adapter discoverable only on its configured host PATH.
    (tmp_path / "acp-host").symlink_to("/usr/bin/env")
    custom_provider.args.insert(0, custom_provider.command)
    custom_provider.command = "acp-host"
    custom_provider.env["PATH"] = SecretStr(str(tmp_path))
    custom_provider.env["ACP_TEST_CALLBACK"] = SecretStr(callback)
    agent = app.connect(
        AcpAgentTentacle(
            "custom",
            app,
            config=AcpAgentConfig(provider=custom_provider, gateway=False),
            deps=app.managers,
        )
    )
    user = await a_user("acp-owner")
    sender = await app.users.link_verified_profile(agent.id, user.username, user)
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id=agent.id,
            chat_type="thread",
            chat_id=str(user.id),
            channel_thread_id=uuid7().hex,
        )
    )
    attachment = await app.files.write(
        UploadFile(BytesIO(b"retained ACP attachment"), filename="notes.txt"),
        owner_id=user.id,
    )
    attachment_path = ""
    try:
        async with agent:
            for method in ("session/new", "session/load"):
                async with invocation_for(
                    agent,
                    conversation_address=thread.key.address(sender.channel_user_id),
                    thread_id=thread.id,
                    owner_id=sender.user_id,
                ) as invocation:
                    proof = Path(invocation.cwd) / "proof"
                    prompt = await app.threads.prepare_prompt(
                        "Run the scripted client callback",
                        [attachment.id]
                        if callback.startswith("fs/") and method == "session/new"
                        else [],
                        invocation=invocation,
                    )
                    if callback.startswith("fs/") and method == "session/new":
                        assert isinstance(prompt, list)
                        attachment_path = str(prompt[-1]).split(": ", 1)[1]
                    custom_provider.env["ACP_TEST_PATH"] = SecretStr(
                        attachment_path if callback.startswith("fs/") else str(proof)
                    )
                    result = await agent.run(
                        prompt,
                        invocation=invocation,
                        conversation_address=thread.key.address(sender.channel_user_id),
                        interactive=False,
                    )
                    if callback == "fs/write_text_file":
                        assert (
                            await anyio.Path(attachment_path).read_text()
                            == "client file"
                        )
                        assert (
                            await app.files.read(attachment.id, owner_id=user.id)
                            == b"retained ACP attachment"
                        )
                        custom_provider.env["ACP_TEST_CALLBACK"] = SecretStr(
                            "fs/read_text_file"
                        )
                assert result.output == "custom harness answer"
                records = [
                    json.loads(line)["message"]
                    for line in (tmp_path / "custom-requests.jsonl")
                    .read_text()
                    .splitlines()
                ]
                capabilities = records[0]["params"]["clientCapabilities"]
                assert capabilities["fs"] == {
                    "readTextFile": True,
                    "writeTextFile": True,
                }
                assert capabilities["terminal"]
                assert any(record.get("method") == method for record in records)
                response = [
                    record for record in records if record.get("id") == "permission"
                ][-1]
                assert "error" not in response
                if callback == "fs/read_text_file":
                    assert response["result"]["content"] == "retained ACP attachment"
                if callback == "fs/write_text_file" and method == "session/load":
                    assert response["result"]["content"] == "client file"
                if callback == "terminal/create":
                    assert response["result"]["terminalId"]
                if cold and method == "session/new":
                    for pool in app.habitats.pools.values():
                        for residence in pool.residences.values():
                            await pool.stop(residence)
                            assert residence.status.phase == "stopped"
    finally:
        await app.habitats.close()
