import asyncio
import socket
from collections.abc import AsyncGenerator
from unittest.mock import AsyncMock

import httpx2
import pytest
from httpcore2 import AsyncNetworkStream, ConnectError
from httpcore2._backends.anyio import AnyIOBackend

from octomate.mcp.transport import (
    McpResponseStream,
    PublicMcpTransport,
    mcp_http_client,
)
from octomate.network import PublicNetwork


class ResponseStream(httpx2.AsyncByteStream):
    def __init__(self, chunks: AsyncGenerator[bytes]) -> None:
        self.chunks: AsyncGenerator[bytes] = chunks
        self.closed: bool = False

    def __aiter__(self) -> AsyncGenerator[bytes]:
        return self.chunks

    async def aclose(self) -> None:
        self.closed = True
        await self.chunks.aclose()


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.1.2.3",
        "169.254.169.254",
        "192.168.1.1",
        "::1",
        "fc00::1",
        "::ffff:127.0.0.1",
        "0.0.0.0",
        "224.0.0.1",
    ],
)
async def test_connections_reject_private_destinations(
    monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    resolve = AsyncMock(
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))]
    )
    connect = AsyncMock()
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    monkeypatch.setattr(AnyIOBackend, "connect_tcp", connect)
    with pytest.raises(ConnectError, match="public addresses"):
        await PublicNetwork().connect_tcp(host="mcp.example", port=443)
    connect.assert_not_awaited()


async def test_dns_is_checked_again_and_socket_uses_checked_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve = AsyncMock(
        side_effect=[
            [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))]
            for address in ("8.8.8.8", "127.0.0.1")
        ]
    )
    stream = AsyncNetworkStream()
    connect = AsyncMock(return_value=stream)
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    monkeypatch.setattr(AnyIOBackend, "connect_tcp", connect)
    network = PublicNetwork()
    assert await network.connect_tcp(host="mcp.example", port=443) is stream
    connect.assert_awaited_once_with(
        host="8.8.8.8",
        port=443,
        timeout=None,
        local_address=None,
        socket_options=None,
    )
    with pytest.raises(ConnectError, match="public addresses"):
        await network.connect_tcp(host="mcp.example", port=443)
    assert connect.await_count == 1


@pytest.mark.parametrize(
    "destination",
    ["https://other.example/mcp", "https://mcp.example/other", "http://127.0.0.1/mcp"],
)
@pytest.mark.parametrize("shared", [False, True])
async def test_transport_rejects_redirects_before_credentials_can_follow(
    monkeypatch: pytest.MonkeyPatch, destination: str, shared: bool
) -> None:
    upstream = AsyncMock(
        return_value=httpx2.Response(307, headers={"Location": destination})
    )
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", upstream)
    async with (
        PublicMcpTransport() as transport,
        mcp_http_client(
            headers={"Authorization": "Bearer secret"},
            follow_redirects=True,
            transport=transport if shared else None,
        ) as client,
    ):
        assert client.follow_redirects is False
        with pytest.raises(httpx2.HTTPStatusError, match="redirects are not allowed"):
            await client.post("https://mcp.example/mcp")
    assert upstream.await_count == 1
    assert upstream.call_args.args[0].url.host == "mcp.example"


async def test_mcp_client_installs_the_guarded_transport() -> None:
    async with mcp_http_client() as client:
        assert isinstance(client._transport, PublicMcpTransport)
        assert client.trust_env is False


async def test_borrowed_pool_keeps_client_credentials_cookies_and_hooks_separate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def respond(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, headers={"Set-Cookie": "owner=first; Path=/"})

    upstream = AsyncMock(side_effect=respond)
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", upstream)
    transport = PublicMcpTransport()
    close = AsyncMock(wraps=transport._pool.aclose)
    monkeypatch.setattr(transport._pool, "aclose", close)
    hook = AsyncMock()
    first = mcp_http_client(
        headers={"Authorization": "Bearer first"}, transport=transport
    )
    second = mcp_http_client(
        headers={"Authorization": "Bearer second"}, transport=transport
    )
    first.event_hooks["response"].append(hook)
    async with transport:
        async with first:
            await first.get("https://mcp.example/file")
        assert first.is_closed
        assert first.cookies["owner"] == "first"
        assert not second.cookies
        close.assert_not_awaited()
        async with second:
            await second.get("https://mcp.example/file")
        assert second.is_closed
        close.assert_not_awaited()
    close.assert_awaited_once()
    hook.assert_awaited_once()
    requests = [call.args[0] for call in upstream.await_args_list]
    assert [request.headers["Authorization"] for request in requests] == [
        "Bearer first",
        "Bearer second",
    ]
    assert all("cookie" not in request.headers for request in requests)


async def test_response_stream_forwards_events_before_draining_to_eof() -> None:
    consumed: list[bytes] = []

    async def chunks() -> AsyncGenerator[bytes]:
        for chunk in (b"progress", b"result", b"trailer"):
            consumed.append(chunk)
            yield chunk

    upstream = ResponseStream(chunks())
    stream = McpResponseStream(upstream)
    assert await anext(stream) == b"progress"
    assert consumed == [b"progress"]
    assert await anext(stream) == b"result"
    assert consumed == [b"progress", b"result"]
    await stream.aclose()
    assert consumed == [b"progress", b"result", b"trailer"]
    assert upstream.closed


async def test_response_stream_closes_when_server_keeps_body_open() -> None:
    async def chunks() -> AsyncGenerator[bytes]:
        yield b"result"
        await asyncio.Event().wait()

    upstream = ResponseStream(chunks())
    stream = McpResponseStream(upstream)
    assert await anext(stream) == b"result"
    async with asyncio.timeout(1):
        await stream.aclose()
    assert upstream.closed


async def test_response_stream_bounds_discarded_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(McpResponseStream, "drain_timeout", 10)
    discarded = 0

    async def chunks() -> AsyncGenerator[bytes]:
        nonlocal discarded
        yield b"result"
        while True:
            await asyncio.sleep(0)
            discarded += 32 * 1024
            yield bytes(32 * 1024)

    upstream = ResponseStream(chunks())
    stream = McpResponseStream(upstream)
    assert await anext(stream) == b"result"
    async with asyncio.timeout(1):
        await stream.aclose()
    assert discarded == 64 * 1024
    assert upstream.closed


async def test_response_stream_cancellation_closes_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(McpResponseStream, "drain_timeout", 10)
    draining = asyncio.Event()

    async def chunks() -> AsyncGenerator[bytes]:
        yield b"result"
        draining.set()
        await asyncio.Event().wait()

    upstream = ResponseStream(chunks())
    stream = McpResponseStream(upstream)
    assert await anext(stream) == b"result"
    async with asyncio.timeout(1), asyncio.TaskGroup() as tasks:
        closing = tasks.create_task(stream.aclose())
        await draining.wait()
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
    assert upstream.closed


async def test_response_stream_read_failure_still_closes_body() -> None:
    async def chunks() -> AsyncGenerator[bytes]:
        yield b"result"
        raise httpx2.ReadError("broken stream")

    upstream = ResponseStream(chunks())
    stream = McpResponseStream(upstream)
    assert await anext(stream) == b"result"
    with pytest.raises(httpx2.ReadError, match="broken stream"):
        await stream.aclose()
    assert upstream.closed
