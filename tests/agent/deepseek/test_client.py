from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from octomate_protocol.deepseek import (
    ClientRequest,
    ErrResult,
    OkResult,
    RpcError,
    RpcResult,
)
from pydantic import HttpUrl, SecretStr

from octomate.types.json import JsonObject
from tentacles.deepseek.client import DeepseekApiClient
from tentacles.deepseek.wire import (
    MuxFrame,
    RemoteNotification,
    SessionAssistantFrame,
)

BASE_URL = "http://127.0.0.1:3080/"


@pytest.mark.parametrize("method", ["commands/execute", "settings/describe"])
async def test_only_command_execution_can_outlast_the_read_timeout(method: str) -> None:
    finished = asyncio.Event()
    body = json.dumps(
        {
            "type": "server-response",
            "rpcId": "slow-response",
            "result": {"ok": True, "value": {"completed": True}},
        }
    ).encode()

    async def respond(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            length = next(
                int(line.split(b":", 1)[1])
                for line in headers.splitlines()
                if line.lower().startswith(b"content-length:")
            )
            await reader.readexactly(length)
            await asyncio.sleep(0.15)
            # The metadata request closes its connection when its deadline expires.
            with contextlib.suppress(ConnectionError):
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                    + body
                )
                await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()
            finished.set()

    server = await asyncio.start_server(respond, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    async with (
        server,
        DeepseekApiClient(
            HttpUrl(url),
            httpx2.AsyncClient(
                base_url=url, timeout=httpx2.Timeout(1, read=0.025), trust_env=False
            ),
        ) as client,
    ):
        try:
            result = await client.remote(method, {})
        finally:
            await asyncio.wait_for(finished.wait(), 1)
        assert client.http_client.timeout.read == 0.025

    if method == "commands/execute":
        assert result == OkResult(value={"completed": True})
    else:
        assert isinstance(result, ErrResult)
        assert result.error.code == "internal"


async def test_mux_preserves_registry_change_notifications() -> None:
    socket = AsyncMock()
    socket.__aiter__.return_value = [
        '{"type":"item","streamId":"$events","value":'
        '{"type":"emit","event":"commands/change","args":[]}}'
    ]
    async with DeepseekApiClient(
        HttpUrl(BASE_URL), httpx2.AsyncClient(base_url=BASE_URL)
    ) as client:
        frames = [frame async for frame in client.mux_frames(socket)]
    assert frames == [
        ("$events", RemoteNotification(type="emit", event="commands/change", args=[]))
    ]


async def test_provider_urls_use_the_active_settings_and_exact_directory_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://env.example/anthropic")
    settings = OkResult(
        value={
            "namespaces": [
                {
                    "ns": "official",
                    "value": {
                        "baseURL": "https://profile.example/anthropic?key=secret"
                    },
                },
                {"ns": "account", "value": {}},
                {
                    "ns": "custom",
                    "value": {
                        "providers": {
                            "team": {"baseURL": "https://proxy.example/private-key"}
                        }
                    },
                },
            ]
        }
    )
    directory = OkResult(
        value=[
            {
                "provider": "deepseek-official",
                "settingsNs": "official",
                "settingsPath": [],
            },
            {
                "provider": "deepseek-account",
                "settingsNs": "account",
                "settingsPath": [],
            },
            {
                "provider": "team",
                "settingsNs": "custom",
                "settingsPath": ["providers", "team"],
                "defaultBaseURL": "https://ignored.example/v1",
            },
            {
                "provider": "deepseek",
                "settingsNs": "custom",
                "settingsPath": ["providers", "deepseek"],
                "defaultBaseURL": "https://directory.example/v1",
            },
        ]
    )
    async with DeepseekApiClient(HttpUrl(BASE_URL), httpx2.AsyncClient()) as client:
        with patch.object(
            client, "remote", side_effect=[settings, directory]
        ) as remote:
            assert await client.answering(discover_providers=True)
        assert [call.args[0] for call in remote.await_args_list] == [
            "settings/describe",
            "llm/listConfigurableProviders",
        ]
        assert client.provider_urls == {
            "deepseek-official": HttpUrl("https://profile.example/anthropic"),
            "deepseek-account": HttpUrl("https://env.example/anthropic"),
            "deepseek": HttpUrl("https://directory.example/v1"),
        }


async def test_provider_directory_is_optional_for_readiness() -> None:
    settings = OkResult(value={"namespaces": []})
    unavailable = ErrResult(error=RpcError(code="unavailable", message="No directory"))
    async with DeepseekApiClient(HttpUrl(BASE_URL), httpx2.AsyncClient()) as client:
        with patch.object(client, "remote", side_effect=[settings, unavailable]):
            assert await client.answering(discover_providers=True)
        assert client.provider_urls == {}


async def test_cookie_exchange_authenticates_http_and_websocket_requests() -> None:
    def respond(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            assert request.url.params["token"] == "launch-token"
            return httpx2.Response(
                303,
                headers={
                    "Location": "/",
                    "Set-Cookie": "dsh-auth-test=signed-cookie; Path=/; HttpOnly",
                },
            )
        assert request.headers["cookie"] == "dsh-auth-test=signed-cookie"
        message = ClientRequest.model_validate_json(request.content)
        return httpx2.Response(
            200,
            json={
                "type": "server-response",
                "rpcId": message.rpc_id,
                "result": {"ok": True, "value": {}},
            },
        )

    client = DeepseekApiClient(
        HttpUrl(BASE_URL),
        httpx2.AsyncClient(base_url=BASE_URL, transport=httpx2.MockTransport(respond)),
    )
    async with client:
        await client.authenticate(SecretStr("launch-token"))
        assert await client.answering()
        with patch(
            "tentacles.deepseek.client.connect", new_callable=AsyncMock
        ) as connect:
            connect.return_value.recv.return_value = '{"type":"item","streamId":"$events","value":{"type":"ready","clientId":"test-client"}}'
            await client.open_mux()
        assert json.loads(connect.return_value.send.call_args.args[0]) == {
            "type": "open",
            "streamId": "$events",
            "endpoint": "$events",
            "payload": {"args": {}},
        }
        connect.assert_awaited_once_with(
            "ws://127.0.0.1:3080/api/remote.mux",
            additional_headers={"Cookie": "dsh-auth-test=signed-cookie"},
        )


@pytest.mark.parametrize("status", [200, 303, 401])
async def test_authentication_requires_a_cookie_exchange(status: int) -> None:
    client = DeepseekApiClient(
        HttpUrl(BASE_URL),
        httpx2.AsyncClient(
            base_url=BASE_URL,
            transport=httpx2.MockTransport(lambda request: httpx2.Response(status)),
        ),
    )
    async with client:
        with pytest.raises(RuntimeError, match="rejected the launch token"):
            await client.authenticate(SecretStr("private-token"))


async def test_authentication_transport_error_does_not_expose_the_token() -> None:
    def fail(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError(str(request.url), request=request)

    client = DeepseekApiClient(
        HttpUrl(BASE_URL),
        httpx2.AsyncClient(base_url=BASE_URL, transport=httpx2.MockTransport(fail)),
    )
    async with client:
        with pytest.raises(RuntimeError) as caught:
            await client.authenticate(SecretStr("private-token"))

    assert "private-token" not in str(caught.value)
    assert caught.value.__suppress_context__


async def test_readiness_still_requires_authentication() -> None:
    client = DeepseekApiClient(
        HttpUrl(BASE_URL),
        httpx2.AsyncClient(
            base_url=BASE_URL,
            transport=httpx2.MockTransport(lambda request: httpx2.Response(401)),
        ),
    )
    async with client:
        with pytest.raises(RuntimeError, match="requires authentication"):
            await client.answering()


@pytest.mark.parametrize("status", [200, 404])
async def test_unavailable_readiness_probe_warns_and_allows_connection(
    status: int, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="tentacles.deepseek.client")
    response = {
        "type": "server-response",
        "rpcId": "probe",
        "result": {
            "ok": False,
            "error": {
                "code": "gateway/definition-unavailable",
                "message": "strict definition was withdrawn",
            },
        },
    }
    async with DeepseekApiClient(
        HttpUrl(BASE_URL),
        httpx2.AsyncClient(
            base_url=BASE_URL,
            transport=httpx2.MockTransport(
                lambda request: httpx2.Response(status, json=response)
            ),
        ),
    ) as client:
        assert await client.answering()
    assert "continuing with model discovery and the Remote connection" in caplog.text


@pytest.mark.parametrize(
    ("result", "outcome"),
    [
        (None, {"kind": "next"}),
        (OkResult(value="allowed-once"), {"kind": "result", "value": "allowed-once"}),
        (OkResult(value={"answers": []}), {"kind": "result", "value": {"answers": []}}),
        (
            ErrResult(error=RpcError(code="cancelled", message="No answer")),
            {
                "kind": "rejected",
                "error": {"name": "Error", "code": "cancelled", "message": "No answer"},
            },
        ),
    ],
)
async def test_remote_event_results_use_the_active_client_identity(
    result: RpcResult | None,
    outcome: JsonObject,
) -> None:
    def respond(request: httpx2.Request) -> httpx2.Response:
        message = ClientRequest.model_validate_json(request.content)
        assert message.method == "$events/result"
        assert message.payload == {
            "args": {"clientId": "client-1", "eventId": "event-1", "outcome": outcome}
        }
        return httpx2.Response(
            200,
            json={
                "type": "server-response",
                "rpcId": message.rpc_id,
                "result": {"ok": True},
            },
        )

    async with DeepseekApiClient(
        HttpUrl(BASE_URL),
        httpx2.AsyncClient(base_url=BASE_URL, transport=httpx2.MockTransport(respond)),
    ) as client:
        client.client_id = "client-1"
        assert (await client.respond("event-1", result)).accepted


async def test_session_stream_waits_for_snapshot_and_keeps_chunks_cursorless() -> None:
    incoming: asyncio.Queue[str] = asyncio.Queue()

    async def frames() -> AsyncIterator[str]:
        while True:
            yield await incoming.get()

    socket = AsyncMock()
    socket.__aiter__.side_effect = frames
    client = DeepseekApiClient(HttpUrl(BASE_URL), httpx2.AsyncClient(base_url=BASE_URL))
    observed: list[MuxFrame] = []

    async def receive() -> None:
        async for _, frame in client.mux_frames(socket):
            observed.append(frame)

    pump = asyncio.create_task(receive())
    follow = asyncio.create_task(client.follow(socket, "session-1"))
    try:
        await asyncio.sleep(0)
        assert not follow.done()
        opened = json.loads(socket.send.call_args.args[0])
        assert opened == {
            "type": "open",
            "streamId": "session-1",
            "endpoint": "session/follow",
            "payload": {
                "args": {
                    "request": {
                        "address": {"kind": "session", "sessionId": "session-1"},
                        "maxMessages": 1,
                        "assistantStream": True,
                    }
                }
            },
        }
        incoming.put_nowait(
            json.dumps(
                {
                    "type": "item",
                    "streamId": "session-1",
                    "value": {"type": "snapshot", "cursor": 99},
                }
            )
        )
        await asyncio.wait_for(follow, 1)
        incoming.put_nowait(
            json.dumps(
                {
                    "type": "item",
                    "streamId": "session-1",
                    "value": {
                        "type": "assistant-stream",
                        "frame": {
                            "type": "chunk",
                            "attemptId": "attempt",
                            "revision": 1,
                            "index": 0,
                            "time": 1,
                            "chunk": {"type": "text-delta", "text": "Hi"},
                        },
                    },
                }
            )
        )
        await asyncio.sleep(0)
        [chunk] = observed
        assert isinstance(chunk, SessionAssistantFrame)
        assert chunk.session_id == "session-1"
        assert "seq" not in chunk.model_dump_json()
        await client.unfollow(socket, "session-1")
        assert json.loads(socket.send.call_args.args[0]) == {
            "type": "cancel",
            "streamId": "session-1",
        }
    finally:
        pump.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await pump
        await client.http_client.aclose()


async def test_connection_refused_reports_an_absent_harness() -> None:
    def refused(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("Connection refused")

    async with DeepseekApiClient(
        HttpUrl(BASE_URL),
        httpx2.AsyncClient(base_url=BASE_URL, transport=httpx2.MockTransport(refused)),
    ) as client:
        assert not await client.answering()
