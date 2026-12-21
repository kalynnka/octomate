"""Outbound connections restricted to public IP addresses."""

from __future__ import annotations

import asyncio
import socket
import ssl
from collections.abc import Iterable

import httpx2
from httpcore2 import AsyncConnectionPool, AsyncNetworkStream, ConnectError
from httpcore2._backends.anyio import AnyIOBackend
from httpcore2._backends.base import SOCKET_OPTION
from pydantic import IPvAnyAddress, TypeAdapter

IP_ADDRESSES = TypeAdapter(list[IPvAnyAddress])


class PublicNetwork(AnyIOBackend):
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
                raise ConnectError("Destinations must resolve only to public addresses")
            # Pass the checked numeric address to the socket layer; TLS still uses
            # the original hostname held by httpcore's connection.
            return await super().connect_tcp(
                host=str(addresses[0][4][0]),
                port=port,
                timeout=timeout,
                local_address=local_address,
                socket_options=socket_options,
            )


class PublicHTTPTransport(httpx2.AsyncHTTPTransport):
    def __init__(self) -> None:
        # HTTPX exposes no network-backend argument. Keep its request/response
        # adapter and supply the httpcore pool at this one dependency boundary.
        self._pool: AsyncConnectionPool = AsyncConnectionPool(
            ssl_context=ssl.create_default_context(),
            network_backend=PublicNetwork(),
        )
