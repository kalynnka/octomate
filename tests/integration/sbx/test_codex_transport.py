"""The core Codex SDK exchanges native RPC with an actual guest app-server."""

import asyncio
import json
import os
from base64 import b64decode, urlsafe_b64encode
from contextlib import AsyncExitStack
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from openai_codex import CodexConfig
from openai_codex.generated.v2_all import FsReadFileResponse, ThreadStartParams
from uuid_utils.compat import uuid7

from octomate.config.habitat import SbxHabitatConfig
from octomate.config.providers import ProvidersConfig
from octomate.habitat import HabitatError
from octomate.habitat.sbx import SbxHabitat
from octomate.managers.habitat import HabitatPool
from octomate.nerve import Nerve
from octomate.providers import ProviderRegistry
from octomate.schemas.habitat import InvocationScope
from tentacles.codex.client import SharedCodex
from tests.integration.native_sandbox.provider import ScriptedProvider, local_provider
from tests.integration.sbx import a_home_volume, cli_pids, remove_sandbox
from tests.support.managers import a_workspace_manager


@pytest.mark.timeout(600)
async def test_guest_codex_rpc_notifications_stderr_and_cleanup(
    sbx_cleanup: AsyncExitStack, caplog: pytest.LogCaptureFixture
) -> None:
    image = os.environ.get("SBX_TEST_IMAGE")
    if not image:
        pytest.fail("Set SBX_TEST_IMAGE to the immutable SDK image reference")
    workspaces = a_workspace_manager()
    pool = HabitatPool(
        name="default",
        config=SbxHabitatConfig(image=image),
        nerve=Nerve(),
        workspaces=workspaces,
        volumes=workspaces.volumes,
    )
    scope = InvocationScope(user_id=uuid7(), conversation_id=uuid7())
    sandbox = pool.residence(scope).habitat
    assert isinstance(sandbox, SbxHabitat)
    assert (
        sandbox.id
        not in (await sandbox.control("ls", quiet=True)).decode().splitlines()
    )
    sbx_cleanup.push_async_callback(remove_sandbox, sandbox)
    sbx_cleanup.push_async_callback(pool.close)
    config = CodexConfig(
        codex_bin="/usr/local/bin/codex",
        cwd="/home/agent/workspace",
        env={"CODEX_HOME": "/home/agent/.codex"},
    )
    handler = AsyncMock(return_value={"decision": "decline"})
    client = SharedCodex(config, handler, instrument=True, habitat=sandbox)
    async with pool.enter(scope, uuid7(), a_home_volume(pool, scope)):
        assert not (sandbox.host_home / ".codex/config.toml").exists()
        await sandbox.control("exec", sandbox.id, "mkdir", "-p", "/home/agent/.codex")
        await client.start()
        assert client.metadata.userAgent is not None
        version = await sandbox.control(
            "exec", sandbox.id, "/usr/local/bin/codex", "--version"
        )
        assert version.decode().split()[-1] in client.metadata.userAgent
        started = await client._client.thread_start(
            ThreadStartParams(cwd=config.cwd, ephemeral=True)
        )
        assert started.thread.cwd.root == config.cwd
        async with asyncio.timeout(15):
            notification = await client._client.next_notification()
            while notification.method != "thread/started":
                notification = await client._client.next_notification()
        pids = await cli_pids(sandbox, argument_pattern="app-serve[r]")
        assert len(pids) == 1, "Expected one guest Codex app-server"
    assert not pool.residence(scope).invocations
    assert client.transport.reader_thread is not None
    assert client.transport.reader_thread.is_alive()
    peer = scope.model_copy(update={"conversation_id": uuid7()})
    async with pool.enter(peer, uuid7(), a_home_volume(pool, peer)):
        await asyncio.gather(*(client.start() for _ in range(4)))
        path = "/home/agent/workspace/large-transcript.txt"
        await sandbox.control(
            "exec",
            sandbox.id,
            "python",
            "-c",
            "from pathlib import Path; import sys; Path(sys.argv[1]).write_bytes(b'transcript line\\n' * 150000)",
            path,
        )
        content = await client._client.request(
            "fs/readFile", {"path": path}, response_model=FsReadFileResponse
        )
        assert b64decode(content.data_base64) == b"transcript line\n" * 150000
        reads = await asyncio.gather(
            *(client._client.thread_read(started.thread.id) for _ in range(4))
        )
        assert {read.thread.id for read in reads} == {started.thread.id}
        assert await cli_pids(sandbox, argument_pattern="app-serve[r]") == pids
        await client.close()
        assert not client.transport.reader_thread.is_alive()
        await sandbox.control(
            "exec",
            sandbox.id,
            "timeout",
            "5",
            "sh",
            "-c",
            'for pid do while test -d "/proc/$pid"; do sleep 0.05; done; done',
            "sh",
            *(str(pid) for pid in pids),
        )
        failed = replace(
            config,
            launch_args_override=(
                "sh",
                "-c",
                "read ignored; echo codex-transport-diagnostic >&2; exit 7",
            ),
        )
        with pytest.raises(HabitatError, match="Habitat process RPC failed") as caught:
            async with SharedCodex(failed, handler, instrument=False, habitat=sandbox):
                pytest.fail("The guest should fail during initialization")
        assert "exit 7" in str(caught.value.__cause__)
        assert "codex-transport-diagnostic" in caplog.text
    assert not pool.residence(scope).invocations
    handler.assert_not_called()


@pytest.mark.timeout(600)
async def test_named_providers_share_a_vm_but_release_keys_independently(
    sbx_cleanup: AsyncExitStack,
) -> None:
    workspaces = a_workspace_manager()
    pool = HabitatPool(
        name="default",
        config=SbxHabitatConfig(image=os.environ["SBX_TEST_IMAGE"]),
        nerve=Nerve(),
        workspaces=workspaces,
        volumes=workspaces.volumes,
    )
    scope = InvocationScope(user_id=uuid7(), conversation_id=uuid7())
    sandbox = pool.residence(scope).habitat
    assert isinstance(sandbox, SbxHabitat)
    sbx_cleanup.push_async_callback(remove_sandbox, sandbox)
    sbx_cleanup.push_async_callback(pool.close)
    registry = ProviderRegistry(
        ProvidersConfig.model_validate(
            [
                {"type": "openai", "name": name, "api_key": f"synthetic-{name}"}
                for name in ("first", "second")
            ]
        )
    )
    async with pool.enter(scope, uuid7(), a_home_volume(pool, scope)):
        home = str(sandbox.mounts["home"])
        address = sbx_cleanup.enter_context(
            local_provider(ScriptedProvider("responses"))
        )
        url = address.replace("127.0.0.1", "host.docker.internal")
        config = CodexConfig(
            cwd=home,
            env={"HOME": home, "CODEX_HOME": ""},
            config_overrides=(f'chatgpt_base_url="{url}"',),
        )
        profile = sandbox.host_home / ".codex"
        assert not (profile / "config.toml").exists()
        auth = profile / "auth.json"
        assert not auth.exists()
        profile.mkdir(exist_ok=True)
        claims = {
            "email": "guest@example.invalid",
            "https://api.openai.com/auth": {"chatgpt_plan_type": "plus"},
        }
        payload = urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        saved = json.dumps(
            {
                "auth_mode": "chatgpt",
                "tokens": {
                    "id_token": f"test.{payload}.test",
                    "access_token": "synthetic-access",
                    "refresh_token": "synthetic-refresh",
                    "account_id": "guest",
                },
                "last_refresh": datetime.now(UTC).isoformat(),
            }
        )
        auth.write_text(saved)
        first, second = [
            SharedCodex(
                config,
                AsyncMock(),
                instrument=False,
                habitat=sandbox,
                provider=registry.get(name),
            )
            for name in ("first", "second")
        ]
        listing = ("secret", "ls", "--sandbox", sandbox.id, "--quiet")
        async with (
            SharedCodex(
                config, AsyncMock(), instrument=False, habitat=sandbox
            ) as guest,
            first,
        ):
            original = await sandbox.control(*listing)
            assert original.strip()
            async with second:
                assert first.credential is not None
                assert second.credential is not None
                assert first.credential.placeholder != second.credential.placeholder
                for client in (first, second):
                    account = (await client.account()).account
                    assert account is not None
                    assert account.root.type == "apiKey"
                account = (await guest.account()).account
                assert account is not None
                assert account.root.type == "chatgpt"
                assert len((await sandbox.control(*listing)).splitlines()) == 2
            assert await sandbox.control(*listing) == original
        assert not (await sandbox.control(*listing)).strip()
        assert auth.read_text() == saved
