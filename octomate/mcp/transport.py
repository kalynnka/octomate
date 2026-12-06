"""An httpx transport for MCP endpoints that connects only to public addresses and
refuses redirects."""

from __future__ import annotations

import asyncio
import socket
import ssl
from collections.abc import AsyncGenerator, AsyncIterator, Iterable
from typing import ClassVar, Self

import anyio
import httpx2
from httpcore2 import AsyncConnectionPool, AsyncNetworkStream, ConnectError
from httpcore2._backends.anyio import AnyIOBackend
from httpcore2._backends.base import SOCKET_OPTION
from pydantic import IPvAnyAddress, TypeAdapter

IP_ADDRESSES = TypeAdapter(list[IPvAnyAddress])


class PublicMcpNetwork(AnyIOBackend):
    """Resolve and pin each connection to a public address, including reconnects."""

    async def connect_tcp(
        self,
        host: str,
        port: int,
        # httpcore's backend contract requires this parameter.
        timeout: float | None = None,  # noqa: ASYNC109
        local_address: str | None = None,
        socket_options: Iterable[SOCKET_OPTION] | None = None,
    ) -> AsyncNetworkStream:
        async with asyncio.timeout(timeout):
            addresses = await asyncio.get_running_loop().getaddrinfo(
                host=host, port=port, type=socket.SOCK_STREAM
            )
            ips = IP_ADDRESSES.validate_python([address[4][0] for address in addresses])
            if not ips or any(not ip.is_global or ip.is_multicast for ip in ips):
                raise ConnectError(
                    "MCP endpoints must resolve only to public addresses"
                )
            # Pass the checked numeric address to the socket layer; TLS still uses
            # the original hostname held by httpcore's connection.
            return await super().connect_tcp(
                host=str(addresses[0][4][0]),
                port=port,
                timeout=timeout,
                local_address=local_address,
                socket_options=socket_options,
            )


# TODO: Remove this adapter and use upstream response handling once our MCP SDK
# version includes the fix: https://github.com/modelcontextprotocol/python-sdk/issues/3953
class McpResponseStream(httpx2.AsyncByteStream):
    """Drain a completed POST's HTTP framing before releasing its connection.

    The MCP SDK closes SSE responses as soon as the RPC result arrives. Limit
    draining to 50 ms and 64 KiB so an open stream cannot hold up closure.
    """

    drain_timeout: ClassVar[float] = 0.05
    drain_limit: ClassVar[int] = 64 * 1024

    def __init__(self, stream: httpx2.AsyncByteStream) -> None:
        self.stream: httpx2.AsyncByteStream = stream
        self.iterator: AsyncIterator[bytes] = aiter(stream)

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> bytes:
        return await anext(self.iterator)

    async def aclose(self) -> None:
        try:
            await self.drain()
        finally:
            try:
                if isinstance(self.iterator, AsyncGenerator):
                    await self.iterator.aclose()
            finally:
                await self.stream.aclose()

    async def drain(self) -> None:
        with anyio.move_on_after(self.drain_timeout):
            remaining = self.drain_limit
            async for chunk in self:
                remaining -= len(chunk)
                if remaining <= 0:
                    break


class PublicMcpTransport(httpx2.AsyncHTTPTransport):
    def __init__(self) -> None:
        # HTTPX exposes no network-backend argument. Keep its request/response
        # adapter and supply the httpcore pool at this one dependency boundary.
        self._pool: AsyncConnectionPool = AsyncConnectionPool(
            ssl_context=ssl.create_default_context(),
            network_backend=PublicMcpNetwork(),
        )

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        response = await super().handle_async_request(request)
        if response.has_redirect_location:
            await response.aclose()
            raise httpx2.HTTPStatusError(
                "Install the final MCP endpoint URL; redirects are not allowed",
                request=request,
                response=response,
            )
        if request.method == "POST" and 200 <= response.status_code < 300:
            if not isinstance(response.stream, httpx2.AsyncByteStream):
                raise TypeError("MCP HTTP responses require an asynchronous stream")
            response.stream = McpResponseStream(response.stream)
        return response


class BorrowedMcpTransport(httpx2.AsyncBaseTransport):
    """Leave the guarded connection pool open when an operation's client closes."""

    def __init__(self, transport: PublicMcpTransport) -> None:
        self.transport: PublicMcpTransport = transport

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        return await self.transport.handle_async_request(request)


def mcp_http_client(
    headers: dict[str, str] | None = None,
    timeout: httpx2.Timeout | None = None,
    auth: httpx2.Auth | None = None,
    follow_redirects: bool = False,
    *,
    transport: PublicMcpTransport | None = None,
) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        headers=headers,
        timeout=timeout or httpx2.Timeout(30),
        auth=auth,
        transport=(
            BorrowedMcpTransport(transport)
            if transport is not None
            else PublicMcpTransport()
        ),
        trust_env=False,
        # A redirect must never carry an instance's credential to another
        # endpoint. Users install the final MCP URL explicitly.
        follow_redirects=False,
    )
