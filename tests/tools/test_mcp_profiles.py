from __future__ import annotations

import asyncio
from typing import Literal

import httpx2
import pytest
from arcanus import Relation
from fastmcp import Client, FastMCP
from mcp.server.caching import CacheHint
from mcp.shared.exceptions import MCPError
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.database import async_session
from octomate.managers.mcp import McpUnavailable
from octomate.mcp import discovery
from octomate.mcp.proxy import InstalledMcpProvider
from octomate.schemas.mcp import OAuthMcp
from octomate.schemas.oauth import OAuthConnection, OAuthGrant
from octomate.schemas.user import UserProfile
from tests.support.managers import fixed_session
from tests.support.users import a_user
from tests.tools.test_mcp import ENCRYPTION_KEY, a_turn, an_upstream
from tests.tools.test_mcp_manager import connected, install_request


@pytest.fixture(autouse=True)
async def db(in_memory_engine: AsyncEngine) -> None:
    return


@pytest.mark.parametrize("path", ["acquire", "provider", "app"])
@pytest.mark.parametrize("mode", ["auto", "legacy"])
@pytest.mark.parametrize("ttl", [None, 60])
async def test_discovery_reuse_preserves_client_lifetimes_and_cached_listings(
    path: Literal["acquire", "provider", "app"],
    mode: Literal["auto", "legacy"],
    ttl: int | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = Octomate()
    user = await a_user()
    instance = await host.mcp.install(user.id, install_request())
    scope = a_turn(UserProfile(user_id=user.id, user=Relation(user)))
    upstream = FastMCP("profiles", instructions="Current instructions", cache_ttl=ttl)

    @upstream.tool
    def answer() -> str:
        return "ready"

    monkeypatch.setattr(InstalledMcpProvider, "client_mode", property(lambda _: mode))
    app = InstalledMcpProvider(host.mcp, fixed_session(scope))

    async def list_tools() -> None:
        if path == "provider":
            provider = await host.mcp.provide(user, instance, mode=mode)
            assert [tool.name for tool in await provider.list_tools()] == ["answer"]
            return
        if path == "app":
            async with await app.client(instance.id) as client:
                assert client.instructions == "Current instructions"
                await client.list_tools()
            return
        async with host.mcp.acquire(user, mcp_id=instance.id, mode=mode) as client:
            assert client.instructions == "Current instructions"
            await client.list_tools()

    async with connected(host.mcp, upstream) as requests:
        for _ in range(2):
            await list_tools()
        listings = 1 if path == "provider" else 2
        assert requests.methods.count("tools/list") == listings
        assert requests.methods.count("server/discover") == (
            (1 if ttl else listings) if mode == "auto" else 0
        )
        assert requests.methods.count("initialize") == (
            listings if mode == "legacy" else 0
        )
        assert requests.closed == listings


async def test_profiles_expire_without_sliding_and_are_copied_per_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 100.0
    monkeypatch.setattr(discovery, "monotonic", lambda: now)
    host = Octomate()
    user = await a_user()
    instance = await host.mcp.install(user.id, install_request())
    upstream = FastMCP("profiles", instructions="original", cache_ttl=60)
    async with connected(host.mcp, upstream) as requests:
        async with host.mcp.acquire(user, mcp_id=instance.id) as first:
            original = first.session.discover_result
        assert original is not None
        original.instructions = "caller mutation"
        upstream.instructions = "updated"
        now = 130.0
        async with host.mcp.acquire(user, mcp_id=instance.id) as reused:
            assert reused.instructions == "original"
            adopted = reused.session.discover_result
            assert adopted is not None
            adopted.instructions = "another caller mutation"
        assert requests.methods.count("server/discover") == 1
        delayed = await host.mcp.transport(user, mcp_id=instance.id)
        now = 160.0
        async with Client(delayed, cache=False) as refreshed:
            assert refreshed.instructions == "updated"
        assert requests.methods.count("server/discover") == 2
        assert requests.closed == 3


async def test_profiles_separate_users_installations_capabilities_and_client_types() -> (
    None
):
    host = Octomate()
    alice, bob = await a_user("alice"), await a_user("bob")
    first = await host.mcp.install(alice.id, install_request())
    second = await host.mcp.install(bob.id, install_request())
    third = await host.mcp.install(
        alice.id, install_request().model_copy(update={"namespace": "other"})
    )
    upstream = FastMCP("profiles", cache_ttl=60, cache_scope="public")
    async with connected(host.mcp, upstream) as requests:
        for user, instance in (
            (alice, first),
            (bob, second),
            (alice, third),
            (alice, first),
        ):
            await host.mcp.catalog(user, mcp_id=instance.id)
        assert requests.methods.count("server/discover") == 3
        await host.mcp.catalog(alice, mcp_id=first.id, supports_mcp_apps=True)
        provider = await host.mcp.provide(alice, first, mode="auto")
        await provider.list_tools()
        assert requests.methods.count("server/discover") == 5
        await host.mcp.catalog(alice, mcp_id=first.id, mode="legacy")
        assert requests.methods.count("initialize") == 1
        assert requests.methods.count("server/discover") == 5


async def test_disable_during_discovery_cannot_restore_the_enabled_profile() -> None:
    host = Octomate()
    user = await a_user()
    instance = await host.mcp.install(user.id, install_request())
    upstream = FastMCP("profiles", instructions="old", cache_ttl=60)
    async with connected(host.mcp, upstream) as requests:
        async with host.mcp.acquire(user, mcp_id=instance.id):
            await host.mcp.disable(user.id, instance.id)
            with pytest.raises(McpUnavailable):
                await host.mcp.transport(user, mcp_id=instance.id)
            await host.mcp.enable(user.id, instance.id)
            upstream.instructions = "new"
        assert (await host.mcp.catalog(user, mcp_id=instance.id)).instructions == "new"
        assert requests.methods.count("server/discover") == 2
        await host.mcp.uninstall(user.id, instance.id)
        assert not host.mcp.profiles


async def test_reauthorization_changes_profile_and_revocation_blocks_cached_metadata() -> (
    None
):
    host = Octomate(oauth_encryption_key=ENCRYPTION_KEY)
    user = await a_user()
    instance = OAuthMcp(
        user_id=user.id,
        namespace="personal/research",
        name="Research",
        url="https://mcp.example/mcp",
    )
    async with async_session() as session:
        session.add(instance)
        await session.commit()

    async def authorize(token: str) -> None:
        async with async_session() as session:
            current = await session.one_or_none(
                OAuthConnection,
                expressions=[OAuthConnection["mcp_id"] == instance.id],
            )
            connection = host.oauth.granted_connection(
                OAuthGrant(
                    access_token=SecretStr(token), subject=token, scopes=[token]
                ),
                user_id=user.id,
                connector_id="mcp",
                mcp_id=instance.id,
                existing=current,
                flow="authorization_code",
            )
            if current is None:
                session.add(connection)
            await session.commit()

    upstream, calls = an_upstream("answer")
    upstream._mcp_server.cache_hints["server/discover"] = CacheHint(ttl_ms=60_000)
    await authorize("old")
    async with connected(host.mcp, upstream) as requests:
        provider = await host.mcp.provide(user, instance, mode="auto")
        tool = await provider.get_tool("answer")
        assert tool is not None
        frontend = FastMCP("proxy", providers=[provider])
        await frontend.call_tool("answer", {})
        assert requests.methods.count("server/discover") == 1
        await authorize("new")
        replacement = await host.mcp.provide(user, instance, mode="auto")
        assert replacement is not provider
        await replacement.list_tools()
        assert requests.methods.count("tools/list") == 2
        await frontend.call_tool("answer", {})
        assert requests.methods.count("server/discover") == 2
        assert calls == ["Bearer old", "Bearer new"]
        await host.oauth.invalidate(user, "mcp", mcp_id=instance.id)
        with pytest.raises(McpUnavailable):
            await host.mcp.provide(user, instance, mode="auto")
        assert requests.methods.count("tools/call") == 2


@pytest.mark.parametrize("failure", ["error", "cancel"])
async def test_failed_or_cancelled_negotiation_is_not_cached(
    failure: Literal["error", "cancel"],
) -> None:
    host = Octomate()
    user = await a_user()
    instance = await host.mcp.install(user.id, install_request())
    upstream = FastMCP("profiles", cache_ttl=60)
    started = asyncio.Event()

    async def reject(request: httpx2.Request) -> httpx2.Response:
        started.set()
        if failure == "cancel":
            await asyncio.Event().wait()
        return httpx2.Response(403, request=request)

    async with connected(host.mcp, upstream) as requests, asyncio.timeout(5):
        original = requests.upstream
        requests.upstream = httpx2.MockTransport(reject)
        pending = asyncio.create_task(host.mcp.catalog(user, mcp_id=instance.id))
        await started.wait()
        if failure == "cancel":
            pending.cancel()
        with pytest.raises(asyncio.CancelledError if failure == "cancel" else MCPError):
            await pending
        assert not host.mcp.profiles
        requests.upstream = original
        await host.mcp.catalog(user, mcp_id=instance.id)
        assert len(host.mcp.profiles) == 1
