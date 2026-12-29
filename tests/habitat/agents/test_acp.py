"""ACP uses the habitat's process, paths and callback address."""

import asyncio
import json
import os
import sys
from dataclasses import replace
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock, MagicMock, Mock

import acp
import pytest
from acp import schema
from acp.utils import notify_model, request_model
from pydantic import SecretStr
from pydantic_ai.providers.deepseek import DeepSeekProvider
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import AcpAgentConfig, OctomateConfig
from octomate.config.habitat import SbxHabitatConfig
from octomate.habitat.reh.client import RehClient
from octomate.habitat.sbx import SbxHabitat
from octomate.mcp.reh import RehMcpGateway
from octomate.schemas.thread import ThreadKey
from octomate.schemas.volumes import Volume
from octomate.tentacles.acp.base import AcpAgentTentacle
from octomate.tentacles.acp.client import AcpProvider, AcpProviderRoute, NativeAcpClient
from tests.agent.acp.test_client import Callbacks
from tests.agent.acp.test_tentacle import custom_provider as custom_provider
from tests.habitat.test_contracts import IMAGE
from tests.support.invocations import invocation_for, prepare_mounts
from tests.support.users import a_user, auth_config


@pytest.fixture
def habitat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command_client: RehClient
) -> SbxHabitat:
    monkeypatch.setattr(SbxHabitat, "rpc", AsyncMock(return_value=command_client))
    monkeypatch.setattr(
        SbxHabitat,
        "bootstrap",
        Mock(side_effect=AssertionError("ACP must launch through habitat RPC")),
    )
    return SbxHabitat(
        mode="hosted",
        config=SbxHabitatConfig(image=IMAGE),
        user_id=uuid7(),
        host_path=tmp_path,
        mounts={
            "home": PurePosixPath(tmp_path),
            "environments": None,
            "attachments": None,
            "tmp": None,
            "working": {},
        },
    )


@pytest.mark.parametrize("cancel", [False, True])
async def test_guest_stream_permissions_cancellation_and_cleanup(
    habitat: SbxHabitat, custom_provider: AcpProvider, tmp_path: Path, cancel: bool
) -> None:
    callbacks = Callbacks()
    alias = tmp_path / "guest-alias"
    alias.symlink_to(tmp_path, target_is_directory=True)
    async with (
        asyncio.timeout(10),
        NativeAcpClient.connect(
            custom_provider,
            callbacks,
            schema.InitializeRequest(protocol_version=1),
            habitat=habitat,
            cwd=str(tmp_path),
        ) as client,
    ):
        session = await client.new_session(
            schema.NewSessionRequest(cwd=str(alias), mcp_servers=[])
        )
        assert session.cwd == str(alias)
        with pytest.raises(ValueError, match="absolute"):
            await client.new_session(
                schema.NewSessionRequest(cwd="relative", mcp_servers=[])
            )
        prompt = asyncio.create_task(
            request_model(
                client.connection,
                "session/prompt",
                schema.PromptRequest(
                    session_id=session.session_id, prompt=[acp.text_block("hello")]
                ),
                schema.PromptResponse,
            )
        )
        await callbacks.asked.wait()
        assert not prompt.done()
        assert callbacks.updates
        if cancel:
            await notify_model(
                client.connection,
                "session/cancel",
                schema.CancelNotification(session_id=session.session_id),
            )
        else:
            callbacks.answered.set()
        assert (await prompt).stop_reason == ("cancelled" if cancel else "end_turn")
    records = [
        json.loads(line)
        for line in (tmp_path / "custom-requests.jsonl").read_text().splitlines()
    ]
    assert records[1]["message"]["params"]["cwd"] == str(alias)
    with pytest.raises(ProcessLookupError):
        os.kill(records[0]["pid"], 0)


async def test_hosted_acp_sends_only_the_installed_placeholder(
    habitat: SbxHabitat,
    custom_provider: AcpProvider,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli = MagicMock()
    install = AsyncMock(returncode=0)
    cli.return_value.__aenter__.return_value = install
    cleanup = AsyncMock()
    monkeypatch.setattr(habitat, "cli", cli)
    monkeypatch.setattr(habitat, "control", cleanup)
    custom_provider.env["ACP_TEST_PROVIDERS"] = SecretStr(
        json.dumps([{"id": "slot", "supported": ["openai-chat"], "required": True}])
    )
    route = AcpProviderRoute("openai-chat", "slot", "openai-chat", "id")
    async with NativeAcpClient.connect(
        custom_provider,
        Callbacks(),
        schema.InitializeRequest(protocol_version=1),
        habitat=habitat,
        cwd=str(tmp_path),
        override=(route, DeepSeekProvider(api_key="synthetic-private")),
    ):
        cleanup.assert_not_called()
        install.communicate.assert_awaited_once_with(b"synthetic-private")
        assert "--host=api.deepseek.com" in cli.call_args.args
        log = (tmp_path / "custom-requests.jsonl").read_text()
        assert "synthetic-private" not in log
        params = json.loads(log.splitlines()[-1])["message"]["params"]
        prefix, placeholder = params["headers"]["Authorization"].split()
        assert prefix == "Bearer"
        assert f"--placeholder={placeholder}" in cli.call_args.args
    cleanup.assert_awaited_once_with(
        "secret",
        "rm",
        "--force",
        f"--sandbox={habitat.id}",
        f"--placeholder={placeholder}",
    )


async def test_guest_startup_failure_preserves_stderr(
    habitat: SbxHabitat, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    provider = AcpProvider(
        command=sys.executable,
        args=[
            "-c",
            "import sys; print('acp-startup-failed', file=sys.stderr); sys.exit(7)",
        ],
    )
    with pytest.raises(ConnectionError):
        async with (
            asyncio.timeout(10),
            NativeAcpClient.connect(
                provider,
                Callbacks(),
                schema.InitializeRequest(protocol_version=1),
                habitat=habitat,
                cwd=str(tmp_path),
            ),
        ):
            pytest.fail("Failed provider must not initialize")
    assert "acp-startup-failed" in caplog.text


async def test_turns_use_guest_paths_home_mcp_and_resume(
    habitat: SbxHabitat,
    custom_provider: AcpProvider,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    in_memory_engine: AsyncEngine,
) -> None:
    app = Octomate(config=OctomateConfig(auth=auth_config()))
    app.habitats.pools["native"] = replace(
        app.habitats.pool("native"), config=habitat.config
    )
    url = "http://127.0.0.1:1234/gateway/proof"
    monkeypatch.setattr(RehMcpGateway, "endpoint", AsyncMock(return_value=url))
    monkeypatch.setattr(SbxHabitat, "prepare", prepare_mounts)
    monkeypatch.setattr(SbxHabitat, "stop", AsyncMock())
    guest = tmp_path / "guest"
    for part in ("tree", "home", "environments"):
        (guest / part).mkdir(parents=True)

    def guest_path(habitat: SbxHabitat, volume: Volume) -> PurePosixPath:
        assert volume.usage is not None
        return PurePosixPath(guest / ("home" if volume.is_profile else volume.usage))

    monkeypatch.setattr(SbxHabitat, "path", guest_path)
    agent = app.connect(
        AcpAgentTentacle(
            "custom",
            app,
            config=AcpAgentConfig(provider=custom_provider),
            deps=app.managers,
        )
    )
    user = await a_user("alice")
    sender = await app.users.link_verified_profile(agent.id, user.username, user)
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id=agent.id,
            chat_type="thread",
            chat_id=str(user.id),
            channel_thread_id=uuid7().hex,
        )
    )
    try:
        async with agent:
            for method in ("session/new", "session/load"):
                async with invocation_for(
                    agent,
                    conversation_address=thread.key.address(sender.channel_user_id),
                    thread_id=thread.id,
                    owner_id=sender.user_id,
                ) as invocation:
                    result = await agent.run(
                        "hello",
                        invocation=invocation,
                        conversation_address=thread.key.address(sender.channel_user_id),
                        interactive=False,
                    )
                assert result.output == "custom harness answer"
                records = [
                    json.loads(line)
                    for line in (tmp_path / "custom-requests.jsonl")
                    .read_text()
                    .splitlines()
                ]
                assert records[0]["home"] == str(guest / "home")
                assert records[0]["codex_home"] is None
                assert records[0]["cwd"] == str(guest / "tree")
                messages = [record["message"] for record in records]
                request = next(
                    item["params"] for item in messages if item.get("method") == method
                )
                assert request["cwd"] == str(guest / "tree")
                assert (
                    await app.conversations.latest_cwd(invocation.conversation.id)
                    == guest / "tree"
                )
                assert request["mcpServers"][0]["url"] == url
                assert request["mcpServers"][0]["headers"] == []
    finally:
        await app.habitats.close()


async def test_cancelling_guest_connection_reaps_process(
    habitat: SbxHabitat,
    custom_provider: AcpProvider,
    tmp_path: Path,
) -> None:
    connected = asyncio.Event()

    async def run() -> None:
        async with NativeAcpClient.connect(
            custom_provider,
            Callbacks(),
            schema.InitializeRequest(protocol_version=1),
            habitat=habitat,
            cwd=str(tmp_path),
        ):
            connected.set()
            await asyncio.Event().wait()

    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        owner = tasks.create_task(run())
        await connected.wait()
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner
    record = json.loads((tmp_path / "custom-requests.jsonl").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(record["pid"], 0)
