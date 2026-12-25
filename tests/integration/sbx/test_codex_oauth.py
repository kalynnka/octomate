"""Exercise external ChatGPT authentication with a real guest and synthetic grants."""

import asyncio
import os
import secrets
from contextlib import AsyncExitStack
from pathlib import Path
from urllib.parse import parse_qs

import httpx2
import pytest
from openai_codex import CodexConfig
from openai_codex.api import Sandbox
from openai_codex.generated.v2_all import (
    ChatgptAuthTokensLoginAccountParams,
    LoginAccountParams,
)
from pydantic_ai.providers.openai_codex import (
    OpenAICodexCredentials,
    OpenAICodexProvider,
)
from uuid_utils.compat import uuid7

from octomate.config.habitat import SbxHabitatConfig
from octomate.habitat.sbx import SbxHabitat
from octomate.schemas.volumes import Volume
from octomate.schemas.volumes.storage import HostDirectory
from octomate.types.json import JsonObject
from tentacles.codex.client import SharedCodex
from tests.integration.native_sandbox.matrix import ToolOutcome
from tests.integration.native_sandbox.provider import ScriptedProvider, local_provider
from tests.integration.sbx import remove_sandbox


@pytest.mark.timeout(600)
async def test_guest_requests_refresh_and_retries_same_turn(
    tmp_path: Path,
    sbx_cleanup: AsyncExitStack,
) -> None:
    owner = uuid7()
    habitat = SbxHabitat(
        mode="hosted",
        config=SbxHabitatConfig(image=os.environ["SBX_TEST_IMAGE"]),
        user_id=owner,
        host_path=tmp_path / "storage",
    )
    sbx_cleanup.push_async_callback(remove_sandbox, habitat)
    sbx_cleanup.push_async_callback(habitat.stop)
    await habitat.prepare(
        Volume(owner_id=owner, usage="sbx", storage=HostDirectory(habitat.host_home))
    )
    home = str(habitat.mounts["home"])
    # Codex parses the claims segment. e30 is an empty JSON object.
    placeholder = "sbx.e30." + secrets.token_urlsafe()
    scope = (f"--sandbox={habitat.id}", f"--placeholder={placeholder}")
    events: list[str] = []

    async def install(access_token: str) -> None:
        async with habitat.cli(
            "--no-input",
            "secret",
            "set-custom",
            *scope,
            "--host=chatgpt.com",
            "--value-stdin",
            stdin=asyncio.subprocess.PIPE,
        ) as process:
            await process.communicate(access_token.encode())
            assert process.returncode == 0

    def exchange(request: httpx2.Request) -> httpx2.Response:
        form = parse_qs(request.content.decode())
        assert form["grant_type"] == ["refresh_token"]
        assert form["refresh_token"] == ["synthetic-refresh"]
        events.append("exchange")
        return httpx2.Response(
            200, json={"access_token": "synthetic-new", "refresh_token": "rotated"}
        )

    http = await sbx_cleanup.enter_async_context(
        httpx2.AsyncClient(transport=httpx2.MockTransport(exchange))
    )
    provider = OpenAICodexProvider(
        credentials=OpenAICodexCredentials(
            account_id="demo",
            access_token="synthetic-old",
            refresh_token="synthetic-refresh",
        ),
        http_client=http,
    )
    credentials, refresh = await provider._prepare_request_credentials()
    await install(credentials.access_token)
    sbx_cleanup.push_async_callback(habitat.control, "secret", "rm", "--force", *scope)

    async def handle(method: str, params: JsonObject | None) -> JsonObject:
        assert method == "account/chatgptAuthTokens/refresh"
        assert params is not None
        assert params["reason"] == "unauthorized"
        assert params["previousAccountId"] == credentials.account_id
        events.append("refresh")
        updated = await refresh()
        assert updated.account_id == credentials.account_id
        await install(updated.access_token)
        events.append("installed")
        return {"accessToken": placeholder, "chatgptAccountId": updated.account_id}

    def authorize(authorization: str | None, account: str | None) -> bool:
        # The local HTTP endpoint sees the placeholder, outside SBX's HTTPS substitution.
        if (
            authorization != f"Bearer {placeholder}"
            or account != credentials.account_id
        ):
            return False
        if not events:
            events.append("401")
            return False
        events.append("retry")
        return True

    model = ScriptedProvider("responses", outcome=ToolOutcome("done"))
    with local_provider(model, authorize=authorize) as address:
        url = address.replace("127.0.0.1", "host.docker.internal")
        config = CodexConfig(
            cwd=home,
            env={"HOME": home, "CODEX_HOME": ""},
            config_overrides=(
                f'chatgpt_base_url="{url}"',
                'model_provider="audit"',
                'model_providers.audit.name="audit"',
                f'model_providers.audit.base_url="{url}/v1"',
                "model_providers.audit.requires_openai_auth=true",
                'model_providers.audit.wire_api="responses"',
                'cli_auth_credentials_store="ephemeral"',
            ),
        )
        async with SharedCodex(
            config, handler=handle, instrument=False, habitat=habitat
        ) as client:
            await client._client.account_login_start(
                LoginAccountParams(
                    root=ChatgptAuthTokensLoginAccountParams(
                        type="chatgptAuthTokens",
                        access_token=placeholder,
                        chatgpt_account_id=credentials.account_id,
                    )
                )
            )
            thread = await client.thread_start(
                model="gpt-5.4-mini",
                cwd=home,
                ephemeral=True,
                sandbox=Sandbox.read_only,
            )
            async with asyncio.timeout(45):
                turn = await thread.run("Respond with done, no tools.")
            assert turn.final_response == "done"
    assert events == ["401", "refresh", "exchange", "installed", "retry"]
    assert provider.credentials.refresh_token == "rotated"
