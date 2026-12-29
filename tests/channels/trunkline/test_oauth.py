"""Native public clients use one read-only grant for identity and live sessions."""

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx2
import pytest
from mcp.shared.auth import OAuthToken as TokenResponse
from pydantic import UUID7, AnyHttpUrl
from pydantic_ai.tools import DeferredToolRequests
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate.base import Octomate
from octomate.config.base import OctomateConfig
from octomate.config.channels import FastapiChannelConfig
from octomate.database import async_session
from octomate.events import ActionBatchEvent, RunActivityChangedEvent
from octomate.nerve import AgentTopic, Impulse, ThreadTopic
from octomate.schemas.authorization import OAuthToken
from octomate.schemas.conversation import Conversation
from octomate.schemas.deferred import DeferredActionBatch, DeferredQuestion
from octomate.schemas.events import MessageEvent
from octomate.schemas.segments import TextSegment
from octomate.schemas.thread import Thread, ThreadKey
from octomate.signals import DeferredActionBatchResponse
from octomate.tentacles.fastapi.base import FastapiTentacle
from tests.channels.trunkline.test_web_app import ConsoleSocket
from tests.managers.test_authorization_routes import (
    BROWSER_HEADERS,
    ORIGIN,
    approve,
    exchange,
    register,
    sign_in,
    start,
)
from tests.support.users import a_linked_profile, a_user, auth_config

RESOURCE = f"{ORIGIN}/api"


@dataclass
class NativeConnection:
    server: Octomate
    browser: httpx2.AsyncClient
    client: httpx2.AsyncClient
    client_id: str
    user_id: UUID7
    tokens: TokenResponse

    def socket(self, path: str, query: str = "") -> ConsoleSocket:
        return ConsoleSocket(
            self.server,
            query,
            path=path,
            headers=[(b"authorization", self.client.headers["Authorization"].encode())],
        )


@pytest.fixture
async def connected(
    in_memory_engine: AsyncEngine, request: pytest.FixtureRequest
) -> AsyncIterator[NativeConnection]:
    config = auth_config()
    config.oauth_issuer_url = AnyHttpUrl(ORIGIN)
    server = Octomate(config=OctomateConfig(auth=config))
    server.connect(
        FastapiTentacle(
            "trunkline",
            server,
            config=FastapiChannelConfig(agents=["codex"]),
            managers=server.managers,
        )
    )
    assert server.auth is not None
    async with (
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=server), base_url=ORIGIN
        ) as browser,
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=server), base_url=ORIGIN
        ) as client,
    ):
        scope: str = request.param if hasattr(request, "param") else "api:read"
        client_id = await register(client, scope=scope)
        ticket = await start(client, client_id, resource=RESOURCE)
        user_id = await sign_in(browser, server.auth)
        code = await approve(browser, ticket, user_id)
        issued = await exchange(client, client_id, code, resource=RESOURCE)
        assert issued.status_code == 200, issued.text
        tokens = TokenResponse.model_validate(issued.json())
        client.headers["Authorization"] = f"Bearer {tokens.access_token}"
        yield NativeConnection(
            server, browser, client, client_id, UUID(user_id), tokens
        )


async def test_native_identity_sessions_pending_requests_and_live_events(
    connected: NativeConnection,
) -> None:
    server, client = connected.server, connected.client
    identity = await client.get("/api/auth/me")
    assert identity.status_code == 200
    assert identity.json()["id"] == str(connected.user_id)
    assert not client.cookies
    for scope in ("hooks", "acp", "mcp"):
        assert (
            await server.bearers.owner(connected.tokens.access_token, scope=scope)
            is None
        )
    thread = await server.threads.ensure(
        ThreadKey(
            channel_tentacle_id="codex", chat_type="thread", chat_id="native-session"
        ),
        native=True,
        owner_id=connected.user_id,
    )
    user = await server.users.get(connected.user_id)
    assert user is not None
    await server.threads.record_native_prompt(
        thread.key.address("alice"),
        message_id="prompt",
        text="Remote task",
        sender=await server.users.link_verified_profile("codex", user.username, user),
        timestamp=datetime.now(UTC),
    )
    conversation = Conversation(
        thread_id=thread.id, agent_tentacle_id="codex", external_id="native-session"
    )
    batch = DeferredActionBatch(
        conversation_id=conversation.id,
        agent_tentacle_id="codex",
        response_mode="live",
        source_address=thread.key.address("alice"),
        target_address=thread.key.address("alice"),
        requests=DeferredToolRequests(),
    )
    question = DeferredQuestion(
        batch_id=batch.id,
        tool_name="ask",
        tool_call_id="question",
        args={"question": "Continue?"},
    )
    async with async_session() as session:
        session.add(conversation)
        await session.flush()
        session.add(batch)
        await session.flush()
        session.add(question)
        await session.commit()
    listing = await client.get("/api/threads")
    assert listing.status_code == 200, listing.text
    assert listing.json()["items"][0]["id"] == str(thread.id)
    conversations = await client.get(f"/api/threads/{thread.id}/conversations")
    assert conversations.status_code == 200, conversations.text
    assert conversations.json()[0]["external_id"] == "native-session"
    batches = await client.get(f"/api/threads/{thread.id}/batches")
    assert batches.status_code == 200, batches.text
    assert batches.json()[0]["questions"][0]["args"]["question"] == "Continue?"

    user_socket = connected.socket("/api/live/user")
    activity = connected.socket("/api/live/activity")
    detail = connected.socket("/api/live", f"thread_id={thread.id}")
    try:
        for socket in (user_socket, activity, detail):
            assert (await asyncio.wait_for(socket.outbound.get(), 2))[
                "type"
            ] == "websocket.accept"
        activity.inbound.put_nowait(
            {
                "type": "websocket.receive",
                "text": json.dumps({"thread_ids": [str(thread.id)]}),
            }
        )
        assert (await asyncio.wait_for(activity.outbound.get(), 2))[
            "type"
        ] == "websocket.send"
        await server.threads.rename(thread, "Remote work")
        update = json.loads(
            (await asyncio.wait_for(user_socket.outbound.get(), 2))["text"]
        )
        assert update["event_kind"] == "thread_title_changed"
        event = RunActivityChangedEvent(activity="thinking", display_text="Thinking")
        server.nerves.events.deliver(
            ThreadTopic(thread.key), Impulse(event, thread.key.address("alice"))
        )
        update = json.loads(
            (await asyncio.wait_for(activity.outbound.get(), 2))["text"]
        )
        assert update["event"]["activity"] == "thinking"
        assert (
            json.loads((await asyncio.wait_for(detail.outbound.get(), 2))["text"])[
                "event_kind"
            ]
            == "run_activity_changed"
        )
        server.nerves.events.deliver(
            ThreadTopic(thread.key),
            Impulse(
                ActionBatchEvent(batch_id=str(batch.id), blocks_run=True),
                thread.key.address("alice"),
            ),
        )
        assert (
            json.loads((await asyncio.wait_for(activity.outbound.get(), 2))["text"])[
                "attention"
            ]
            is True
        )
    finally:
        for socket in (user_socket, activity, detail):
            await socket.leave()
    assert not server.nerves.events.subscribers


async def test_preferences_are_a_private_replaceable_backup(
    connected: NativeConnection,
) -> None:
    path = "/api/system/profile/preferences"
    browser = connected.browser
    other = await a_user("other")
    users = connected.server.users
    await users.update_preferences(other.id, {"agents": {"other": {}}})
    assert (await browser.get(path)).json() == {}

    backup = {
        "agent": "claude",
        "agents": {
            "codex": {"provider": "shared"},
            "claude": {
                "habitat": {"name": "tools", "mode": "hosted", "future_option": 5},
                "future_setting": True,
            },
        },
        "display": [True, 1, None],
    }
    saved = await browser.put(
        path, params={"user_id": str(other.id)}, json=backup, headers=BROWSER_HEADERS
    )
    assert saved.status_code == 204
    restored = await connected.client.get(path, params={"user_id": str(other.id)})
    assert restored.json() == backup
    assert restored.headers["cache-control"] == "no-store"
    assert await users.saved_preferences(other.id) == {"agents": {"other": {}}}
    assert "preferences" not in (await browser.get("/api/auth/me")).json()
    assert (
        "preferences" not in (await browser.get("/api/system/profile")).json()["user"]
    )

    for payload in (
        ["invalid"],
        {"agent": ""},
        {"agent": 1},
        {"agents": {"codex": {"provider": 1}}},
        {"agents": {"codex": {"habitat": {"name": "tools"}}}},
        {"agents": {"codex": {"habitat": {"mode": "hosted"}}}},
        {"agents": {"codex": {"habitat": {"name": "tools", "mode": "unknown"}}}},
        {"agents": {"codex": {"habitat": {"name": "../invalid", "mode": "hosted"}}}},
    ):
        invalid = await browser.put(path, json=payload, headers=BROWSER_HEADERS)
        assert invalid.status_code == 422
    assert (await browser.get(path)).json() == backup
    assert (
        await browser.put(path, json={}, headers=BROWSER_HEADERS)
    ).status_code == 204
    assert (await browser.get(path)).json() == {}


@pytest.mark.parametrize("connected", ["api:write"], indirect=True)
async def test_preference_write_grant_cannot_read_the_backup(
    connected: NativeConnection,
) -> None:
    path = "/api/system/profile/preferences"
    client = connected.client
    assert (await client.get(path)).status_code == 403
    assert (await client.put(path, json={"theme": "dark"})).status_code == 204
    assert (await connected.browser.get(path)).json() == {"theme": "dark"}
    client.headers.pop("Authorization")
    assert (await client.get(path)).status_code == 401
    assert (await client.put(path, json={})).status_code == 401


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("PUT", "/api/system/profile/preferences"),
        ("POST", "/api/threads/new/messages"),
        ("POST", "/api/threads/batches/{id}/resolve"),
        ("POST", "/api/threads/{id}/teleport"),
        ("POST", "/api/threads/{id}/summon"),
        ("POST", "/api/threads/{id}/interrupt"),
        ("PATCH", "/api/threads/conversations/{id}/permission-mode"),
        ("PATCH", "/api/threads/conversations/{id}/effort"),
        ("POST", "/api/auth/api-keys"),
        ("GET", "/api/auth/api-keys"),
        ("POST", "/oauth/consent/decide"),
    ],
)
async def test_read_only_grant_cannot_authorize_controls_even_with_browser_cookie(
    connected: NativeConnection,
    method: str,
    path: str,
) -> None:
    response = await connected.browser.request(
        method,
        path.format(id=connected.user_id),
        json={},
        headers={
            **BROWSER_HEADERS,
            "Authorization": connected.client.headers["Authorization"],
        },
    )
    assert response.status_code == 403, response.text


async def test_refresh_reconnection_revocation_and_browser_isolation(
    connected: NativeConnection,
) -> None:
    client = connected.client
    rotated = await connected.browser.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "client_id": connected.client_id,
            "refresh_token": connected.tokens.refresh_token,
            "resource": RESOURCE,
        },
    )
    assert rotated.status_code == 200
    tokens = TokenResponse.model_validate(rotated.json())
    assert tokens.refresh_token != connected.tokens.refresh_token
    client.headers["Authorization"] = f"Bearer {tokens.access_token}"
    socket = connected.socket("/api/live/user")
    assert (await asyncio.wait_for(socket.outbound.get(), 2))[
        "type"
    ] == "websocket.accept"
    await socket.leave()
    assert (
        await connected.browser.post(
            "/oauth/revoke",
            data={
                "client_id": connected.client_id,
                "token": tokens.refresh_token,
            },
        )
    ).status_code == 200
    assert (await client.get("/api/auth/me")).status_code == 401
    refused = connected.socket("/api/live/user")
    assert (await asyncio.wait_for(refused.outbound.get(), 2))["status"] == 401
    await refused.task
    assert (
        await connected.browser.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "client_id": connected.client_id,
                "refresh_token": tokens.refresh_token,
                "resource": RESOURCE,
            },
        )
    ).json()["error"] == "invalid_grant"
    assert (await connected.browser.get("/api/auth/me")).status_code == 200
    assert not connected.server.nerves.events.subscribers


@pytest.mark.parametrize(
    "invalid", ["expired", "scope", "resource", "hooks", "malformed"]
)
async def test_invalid_bearers_do_not_fall_back_to_browser_login(
    connected: NativeConnection,
    invalid: str,
) -> None:
    async with async_session() as session:
        token = await session.first(OAuthToken)
        assert token is not None
        if invalid == "expired":
            token.access_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        elif invalid == "scope":
            token.scopes = ["mcp"]
        await session.commit()
    if invalid in {"resource", "hooks"}:
        scope = "hooks" if invalid == "hooks" else "mcp"
        resource = RESOURCE if invalid == "hooks" else f"{ORIGIN}/mcp"
        client_id = await register(connected.client, scope=scope)
        ticket = await start(connected.client, client_id, resource=resource)
        code = await approve(connected.browser, ticket, str(connected.user_id))
        issued = await exchange(connected.browser, client_id, code, resource=resource)
        assert issued.status_code == 200, issued.text
        connected.client.headers["Authorization"] = (
            f"Bearer {issued.json()['access_token']}"
        )
    if invalid == "malformed":
        connected.client.headers["Authorization"] = "Bearer unknown"
    response = await connected.browser.get(
        "/api/auth/me",
        headers={
            "Authorization": connected.client.headers["Authorization"],
        },
    )
    expected = 403 if invalid in {"scope", "hooks"} else 401
    assert response.status_code == expected
    challenge = (
        "insufficient_scope" if expected == 403 else "oauth-protected-resource/api"
    )
    assert challenge in response.headers["www-authenticate"]
    refused = connected.socket("/api/live/activity")
    assert (await asyncio.wait_for(refused.outbound.get(), 2))["status"] == expected
    await refused.task


async def test_denied_consent_returns_to_native_callback(
    connected: NativeConnection,
) -> None:
    ticket = await start(connected.client, connected.client_id, resource=RESOURCE)
    denied = await connected.browser.post(
        "/oauth/consent/decide",
        headers=BROWSER_HEADERS,
        json={
            "ticket": ticket,
            "expected_user_id": str(connected.user_id),
            "approve": False,
        },
    )
    assert denied.status_code == 200
    callback = parse_qs(urlsplit(denied.json()["redirect_uri"]).query)
    assert callback["error"] == ["access_denied"]
    assert callback["state"] == ["client-state"]
    assert "code" not in callback


async def test_session_access_matches_browser_for_shared_and_private_threads(
    connected: NativeConnection,
) -> None:
    server, client = connected.server, connected.client
    other = await a_user("other")
    private = await server.threads.ensure(
        ThreadKey(channel_tentacle_id="codex", chat_type="thread", chat_id="private"),
        native=True,
        owner_id=other.id,
    )
    shared_key = ThreadKey(
        channel_tentacle_id="slack", chat_type="group", chat_id="shared"
    )
    shared = await server.threads.ensure(shared_key)
    user = await server.users.get(connected.user_id)
    assert user is not None
    await server.threads.record_inbounds(
        [
            MessageEvent(
                tentacle_id="slack",
                chat_type="group",
                chat_id="shared",
                user_id="alice",
                sender=await a_linked_profile(server.users, "slack", "alice", user.id),
                segments=[TextSegment(data={"text": "Hello"})],
            )
        ]
    )
    for reader in (connected.browser, client):
        listing = await reader.get("/api/threads")
        assert {row["id"] for row in listing.json()["items"]} == {str(shared.id)}
        assert (await reader.get(f"/api/threads/{shared.id}")).status_code == 200
        assert (await reader.get(f"/api/threads/{private.id}")).status_code == 404
        assert (
            await reader.get(f"/api/threads/{shared.id}/batches")
        ).status_code == 403
        for thread_id, status in ((shared.id, 403), (private.id, 404)):
            search = await reader.post(
                f"/api/threads/{thread_id}/messages/search",
                json={"query": "Hello"},
                headers=BROWSER_HEADERS if reader is connected.browser else None,
            )
            assert search.status_code == status
    allowed = connected.socket("/api/live/activity")
    assert (await asyncio.wait_for(allowed.outbound.get(), 2))[
        "type"
    ] == "websocket.accept"
    allowed.inbound.put_nowait(
        {
            "type": "websocket.receive",
            "text": json.dumps({"thread_ids": [str(shared.id)]}),
        }
    )
    assert (await asyncio.wait_for(allowed.outbound.get(), 2))[
        "type"
    ] == "websocket.send"
    await allowed.leave()
    for path, query in (
        ("/api/live/activity", ""),
        ("/api/live", f"thread_id={private.id}"),
        ("/api/live", f"thread_id={shared.id}"),
    ):
        refused = connected.socket(path, query)
        message = await asyncio.wait_for(refused.outbound.get(), 2)
        if message["type"] == "websocket.accept":
            refused.inbound.put_nowait(
                {
                    "type": "websocket.receive",
                    "text": json.dumps({"thread_ids": [str(private.id)]}),
                }
            )
            message = await asyncio.wait_for(refused.outbound.get(), 2)
        assert message["type"] == "websocket.close"
        assert message["code"] == 1008
        await refused.task
    assert not server.nerves.events.subscribers


@pytest.fixture
async def pending_batch(connected: NativeConnection) -> DeferredActionBatch:
    server = connected.server
    user = await server.users.get(connected.user_id)
    assert user is not None
    thread = await server.threads.ensure(
        ThreadKey(
            channel_tentacle_id="trunkline",
            chat_type="thread",
            chat_id=str(user.id),
            channel_thread_id="task",
        ),
        owner_id=user.id,
    )
    await server.threads.record_inbounds(
        [
            MessageEvent(
                tentacle_id="trunkline",
                chat_type="thread",
                chat_id=str(user.id),
                channel_thread_id="task",
                user_id=str(user.id),
                sender=await server.users.link_verified_profile(
                    "trunkline", str(user.id), user
                ),
                segments=[TextSegment(data={"text": "A task"})],
            )
        ]
    )
    conversation = Conversation(thread_id=thread.id, agent_tentacle_id="codex")
    batch = DeferredActionBatch(
        conversation_id=conversation.id,
        agent_tentacle_id="codex",
        response_mode="live",
        source_address=thread.key.address(str(user.id)),
        target_address=thread.key.address(str(user.id)),
        requests=DeferredToolRequests(),
    )
    async with async_session() as session:
        session.add(conversation)
        await session.flush()
        session.add(batch)
        await session.commit()
    return batch


@pytest.mark.parametrize(
    "connected", ["api:read", "api:write", "api:read api:write"], indirect=True
)
async def test_browser_and_oauth_use_the_same_endpoint_permissions(
    connected: NativeConnection,
    pending_batch: DeferredActionBatch,
) -> None:
    scopes = (connected.tokens.scope or "").split()
    assert (await connected.client.get("/api/auth/me")).status_code == (
        200 if "api:read" in scopes else 403
    )
    live = connected.socket("/api/live/user")
    handshake = await asyncio.wait_for(live.outbound.get(), 2)
    if "api:read" in scopes:
        assert handshake["type"] == "websocket.accept"
        await live.leave()
    else:
        assert handshake["status"] == 403
        await live.task
    path = f"/api/threads/batches/{pending_batch.id}/resolve"
    async with connected.server.nerves.signals.subscribe(
        AgentTopic("codex")
    ) as signals:
        response = await connected.client.post(path, json={})
        assert response.status_code == (202 if "api:write" in scopes else 403), (
            response.text
        )
        if "api:write" in scopes:
            signal = await asyncio.wait_for(anext(signals), 2)
            assert isinstance(signal, DeferredActionBatchResponse)
            assert signal.batch_id == pending_batch.id
            assert signal.responder_id == str(connected.user_id)
        assert (await connected.browser.post(path, json={})).status_code == 403
        assert (
            await connected.browser.post(path, json={}, headers=BROWSER_HEADERS)
        ).status_code == 202
        assert isinstance(
            await asyncio.wait_for(anext(signals), 2), DeferredActionBatchResponse
        )
        assert (
            await connected.browser.post(
                path, json={}, headers={"Authorization": "Bearer invalid"}
            )
        ).status_code == 401


@pytest.mark.parametrize("connected", ["api:write"], indirect=True)
async def test_write_grant_preserves_thread_ownership(
    connected: NativeConnection,
    pending_batch: DeferredActionBatch,
) -> None:
    other = await a_user("other-owner")
    async with async_session() as session:
        conversation = await session.get(Conversation, pending_batch.conversation_id)
        assert conversation is not None
        thread = await session.get(Thread, conversation.thread_id)
        assert thread is not None
        thread.owner_id = other.id
        await session.commit()
    path = f"/api/threads/batches/{pending_batch.id}/resolve"
    for client, headers in (
        (connected.client, {}),
        (connected.browser, BROWSER_HEADERS),
    ):
        response = await client.post(path, json={}, headers=headers)
        assert response.status_code == 403
        assert (
            response.json()["detail"] == "Only the thread owner may control this task"
        )


@pytest.mark.parametrize(
    "connected", ["api:write", "api:read api:write"], indirect=True
)
async def test_api_write_cannot_manage_account_security(
    connected: NativeConnection,
) -> None:
    for method, path in (
        ("GET", "/api/auth/api-keys"),
        ("POST", "/api/auth/api-keys"),
        ("POST", "/api/auth/password"),
        ("POST", "/oauth/consent/decide"),
    ):
        response = await connected.client.request(
            method, path, json={}, headers=BROWSER_HEADERS
        )
        assert response.status_code == 403, response.text
        assert response.json()["detail"] == "Browser session required"


@pytest.mark.parametrize("connected", ["api:read api:write"], indirect=True)
async def test_refresh_can_remove_write_permission(
    connected: NativeConnection,
    pending_batch: DeferredActionBatch,
) -> None:
    rotated = await connected.browser.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "client_id": connected.client_id,
            "refresh_token": connected.tokens.refresh_token,
            "resource": RESOURCE,
            "scope": "api:read",
        },
    )
    assert rotated.status_code == 200, rotated.text
    tokens = TokenResponse.model_validate(rotated.json())
    connected.client.headers["Authorization"] = f"Bearer {tokens.access_token}"
    assert (await connected.client.get("/api/auth/me")).status_code == 200
    assert (
        await connected.client.post(
            f"/api/threads/batches/{pending_batch.id}/resolve", json={}
        )
    ).status_code == 403
    widened = await connected.browser.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "client_id": connected.client_id,
            "refresh_token": tokens.refresh_token,
            "resource": RESOURCE,
            "scope": "api:read api:write",
        },
    )
    assert widened.status_code == 400
    assert widened.json()["error"] == "invalid_scope"


@pytest.mark.parametrize("connected", ["api:write"], indirect=True)
async def test_catalog_reads_remain_protected_without_router_wide_scope(
    connected: NativeConnection,
) -> None:
    connected.browser.cookies.clear()
    for path in (
        "/api/system/health",
        "/api/system/channels",
        "/api/agents",
        "/api/agents/routes",
        "/api/agents/permissions",
        "/api/agents/options",
        "/api/agents/providers",
    ):
        assert (await connected.browser.get(path)).status_code == 401
        response = await connected.client.get(path)
        assert response.status_code == 403
        assert 'scope="api:read"' in response.headers["www-authenticate"]


@pytest.mark.parametrize(
    "connected", ["api:read", "api:write", "api:read api:write"], indirect=True
)
async def test_project_reads_and_interrupts_require_their_respective_scopes(
    connected: NativeConnection,
    pending_batch: DeferredActionBatch,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with async_session() as session:
        conversation = await session.get(Conversation, pending_batch.conversation_id)
        assert conversation is not None
        thread = await session.get(Thread, conversation.thread_id)
        assert thread is not None
    scopes = (connected.tokens.scope or "").split()
    path = f"/api/threads/{thread.id}"
    response = await connected.client.get(f"{path}/projects")
    assert response.status_code == (200 if "api:read" in scopes else 403)
    if "api:read" in scopes:
        assert response.json() == []
    interrupt = Mock(return_value=True)
    monkeypatch.setattr(connected.server, "interrupt_thread", interrupt)
    response = await connected.client.post(f"{path}/interrupt")
    assert response.status_code == (202 if "api:write" in scopes else 403)
    if "api:write" in scopes:
        interrupt.assert_called_once_with(thread.key)
    else:
        interrupt.assert_not_called()
    interrupt.reset_mock()
    response = await connected.browser.post(f"{path}/interrupt")
    assert response.status_code == 403
    assert response.json()["detail"] == "Missing X-Octomate-Request header"
    interrupt.assert_not_called()
    response = await connected.browser.post(
        f"{path}/interrupt", headers=BROWSER_HEADERS
    )
    assert response.status_code == 202
    interrupt.assert_called_once_with(thread.key)
