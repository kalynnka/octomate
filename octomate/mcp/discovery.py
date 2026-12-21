"""Reuse fresh discovery metadata without retaining upstream client sessions."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from time import monotonic
from typing import Literal, Unpack

import httpx2
from cachetools import LRUCache
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.client.transports.base import SessionKwargs, TransportOptions
from mcp import ClientSession
from mcp.client.caching import MAX_TTL_MS
from mcp.shared._httpx_utils import McpHttpClientFactory
from mcp.types import DiscoverResult
from pydantic import UUID7

# Immutable, hashable `(name, value)` HTTP header pairs sent to an upstream MCP
# server and included directly in `DiscoveryKey` cache keys.
type McpHeaders = tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class DiscoveryKey:
    installation_id: UUID7
    url: str
    revision: datetime
    authorization: str
    mode: Literal["auto", "legacy"]
    supports_mcp_apps: bool
    proxy: bool
    headers: McpHeaders = ()  # Non-secret tentacle request headers.


@dataclass(frozen=True)
class DiscoveryProfile:
    result: DiscoverResult
    expires_at: float


class CachedDiscoveryTransport(StreamableHttpTransport):
    """Adopt fresh metadata at connection time and retain new discoveries on exit."""

    def __init__(
        self,
        *,
        key: DiscoveryKey,
        profiles: LRUCache[DiscoveryKey, DiscoveryProfile],
        headers: dict[str, str],
        auth: httpx2.Auth | None,
        httpx_client_factory: McpHttpClientFactory,
    ) -> None:
        super().__init__(
            key.url,
            headers=headers,
            auth=auth,
            httpx_client_factory=httpx_client_factory,
            max_sse_event_size=16 * 1024 * 1024,
        )
        self.key: DiscoveryKey = key
        self.profiles: LRUCache[DiscoveryKey, DiscoveryProfile] = profiles

    @asynccontextmanager
    async def connect_session(
        self,
        *,
        transport_options: TransportOptions | None = None,
        **session_kwargs: Unpack[SessionKwargs],
    ) -> AsyncGenerator[ClientSession]:
        async with super().connect_session(
            transport_options=transport_options, **session_kwargs
        ) as session:
            started = monotonic()
            previous = self.profiles.get(self.key)
            reused = previous is not None and previous.expires_at > started
            if reused and previous is not None:
                session.adopt(previous.result.model_copy(deep=True))
            yield session
            result = session.discover_result
            if (
                not reused
                and result is not None
                and result.ttl_ms > 0
                and self.profiles.get(self.key) is previous
            ):
                self.profiles[self.key] = DiscoveryProfile(
                    result=result.model_copy(deep=True),
                    expires_at=started + min(result.ttl_ms, MAX_TTL_MS) / 1000,
                )
