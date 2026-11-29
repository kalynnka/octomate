"""Native hooks and streams retain the authenticated session owner's boundary."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from octomate_cli.tentacles.claude import CLAUDE_HOOK_PATH
from octomate_cli.tentacles.codex import CODEX_HOOK_PATH
from octomate_cli.tentacles.deepseek import DEEPSEEK_HOOK_PATH
from octomate_protocol.stream import STREAM_PROTOCOL, StreamEof, StreamHello
from pydantic import AnyHttpUrl, SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.websockets import WebSocketDisconnect
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import OctomateConfig
from octomate.database import async_session
from octomate.schemas.auth import UserApiKey
from octomate.schemas.authorization import OAuthClient, OAuthGrant, OAuthToken
from octomate.schemas.thread import ThreadKey
from octomate.schemas.user import UserProfile
from tests.agent.core.test_hook_auth import SECRET, client_for
from tests.support.users import a_api_key, a_user, auth_config


async def test_other_user_cannot_rename_an_attached_session(
    in_memory_engine: AsyncEngine,
) -> None:
    bob = await a_user("bob")
    await a_api_key(bob, "bob-hook-secret")
    host = Octomate(config=OctomateConfig(auth=auth_config()))
    session_id = str(uuid7())
    owner_headers = {"Authorization": f"Bearer {SECRET.get_secret_value()}"}
    with (
        client_for(CODEX_HOOK_PATH, host) as client,
        client.websocket_connect(
            f"{CODEX_HOOK_PATH}/stream", headers=owner_headers
        ) as socket,
    ):
        socket.send_text(
            StreamHello(
                protocol=STREAM_PROTOCOL,
                session_id=session_id,
                transcript_path=f"/client/{session_id}.jsonl",
            ).model_dump_json()
        )
        assert socket.receive_json()["type"] == "welcome"
        event = {
            "hook_event_name": "SessionStart",
            "session_id": session_id,
            "session_name": "Owner's session",
        }
        assert (
            client.post(CODEX_HOOK_PATH, json=event, headers=owner_headers).status_code
            == 200
        )
        response = client.post(
            CODEX_HOOK_PATH,
            json={**event, "session_name": "Changed by another user"},
            headers={"Authorization": "Bearer bob-hook-secret"},
        )
        socket.send_text(StreamEof().model_dump_json())
    assert response.status_code == 403
    thread = await host.threads.ensure(
        ThreadKey(channel_tentacle_id="codex", chat_type="thread", chat_id=session_id)
    )
    assert thread.title == "Owner's session"


@pytest.mark.parametrize(
    "path", [CLAUDE_HOOK_PATH, CODEX_HOOK_PATH, DEEPSEEK_HOOK_PATH]
)
@pytest.mark.parametrize("credential", ["api_key", "oauth"])
async def test_other_user_cannot_reconnect_or_control_a_native_session(
    in_memory_engine: AsyncEngine, path: str, credential: str
) -> None:
    alice, bob = await a_user("alice"), await a_user("bob")
    await a_api_key(bob, "bob-hook-secret")
    host = Octomate(config=OctomateConfig(auth=auth_config()))
    bearer = SecretStr("alice-hook-secret")
    if credential == "api_key":
        await a_api_key(alice, bearer.get_secret_value())
    else:
        assert host.auth is not None
        host.auth.config.oauth_issuer_url = AnyHttpUrl("https://octomate.test")
        oauth_client = OAuthClient(
            name="Native harness",
            redirect_uris=["http://127.0.0.1:49152/callback"],
            scopes=["hooks"],
        )
        grant = OAuthGrant(
            client_id=oauth_client.id,
            user_id=alice.id,
            resource="https://octomate.test/api",
            scopes=["hooks"],
            expires_at=datetime.now(UTC) + timedelta(days=1),
        )
        token = OAuthToken(
            grant_id=grant.id,
            access_token_hash=host.auth.hash_token(
                bearer, host.auth.config.access_token_salt
            ),
            refresh_token_hash=host.auth.hash_token(
                SecretStr("alice-refresh-secret"), host.auth.config.refresh_token_salt
            ),
            scopes=["hooks"],
            access_expires_at=datetime.now(UTC) + timedelta(minutes=15),
        )
        async with async_session() as session:
            session.add(oauth_client)
            session.add(grant)
            session.add(token)
            await session.commit()
    session_id = str(uuid7())
    owner_headers = {"Authorization": f"Bearer {bearer.get_secret_value()}"}
    other_headers = {"Authorization": "Bearer bob-hook-secret"}
    hello = StreamHello(
        protocol=STREAM_PROTOCOL,
        session_id=session_id,
        transcript_path=f"/client/{session_id}.jsonl",
    ).model_dump_json()
    event = {"hook_event_name": "UserPromptSubmit", "session_id": session_id}
    with client_for(path, host) as client:
        assert client.post(path, json=event, headers=owner_headers).status_code == 200
        with client.websocket_connect(
            f"{path}/stream", headers=other_headers
        ) as socket:
            socket.send_text(hello)
            with pytest.raises(WebSocketDisconnect) as denied:
                socket.receive_json()
            assert denied.value.code == 1008
        with client.websocket_connect(
            f"{path}/stream", headers=owner_headers
        ) as socket:
            socket.send_text(hello)
            assert socket.receive_json()["type"] == "welcome"
            socket.send_text(StreamEof().model_dump_json())
        denied_hook = client.post(path, json=event, headers=other_headers)
        assert denied_hook.status_code == 403
        assert "bob-hook-secret" not in denied_hook.text
        assert bearer.get_secret_value() not in denied_hook.text
    thread = await host.threads.ensure(
        ThreadKey(
            channel_tentacle_id=path.split("/")[-1],
            chat_type="thread",
            chat_id=session_id,
        )
    )
    assert thread.owner_id == alice.id


@pytest.mark.parametrize(
    "path", [CLAUDE_HOOK_PATH, CODEX_HOOK_PATH, DEEPSEEK_HOOK_PATH]
)
@pytest.mark.parametrize("invalidity", ["expired", "revoked", "wrong_scope"])
async def test_stale_or_wrong_scope_hook_keys_cannot_claim_a_session(
    in_memory_engine: AsyncEngine, path: str, invalidity: str
) -> None:
    bob = await a_user("bob")
    key = await a_api_key(
        bob,
        "bob-hook-secret",
        scopes=["mcp"] if invalidity == "wrong_scope" else ["hooks"],
    )
    async with async_session() as session:
        stored = await session.get(UserApiKey, key.id)
        assert stored is not None
        if invalidity == "expired":
            stored.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        elif invalidity == "revoked":
            stored.revoked_at = datetime.now(UTC)
        await session.commit()
    host = Octomate(config=OctomateConfig(auth=auth_config()))
    with client_for(path, host) as client:
        response = client.post(
            path,
            json={"hook_event_name": "UserPromptSubmit", "session_id": str(uuid7())},
            headers={"Authorization": "Bearer bob-hook-secret"},
        )
    assert response.status_code == 401
    assert "bob-hook-secret" not in response.text


async def test_concurrent_claims_have_one_owner_and_survive_manager_replacement(
    in_memory_engine: AsyncEngine,
) -> None:
    alice, bob = await a_user("alice"), await a_user("bob")
    host = Octomate()
    key = ThreadKey(
        channel_tentacle_id="codex", chat_type="thread", chat_id=str(uuid7())
    )
    outcomes = await asyncio.gather(
        *(
            host.threads.ensure(key, native=True, owner_id=user.id)
            for user in (alice, bob)
        ),
        return_exceptions=True,
    )
    assert sum(isinstance(outcome, PermissionError) for outcome in outcomes) == 1
    restarted = Octomate()
    thread = await restarted.threads.ensure(key, native=True)
    owner, other = (alice, bob) if thread.owner_id == alice.id else (bob, alice)
    assert (
        await restarted.threads.ensure(key, native=True, owner_id=owner.id)
    ).id == thread.id
    with pytest.raises(PermissionError, match="another user"):
        await restarted.threads.ensure(key, native=True, owner_id=other.id)


@pytest.mark.parametrize("conflicting", [False, True])
async def test_unowned_session_is_claimed_by_caller_regardless_of_stored_participants(
    in_memory_engine: AsyncEngine, conflicting: bool
) -> None:
    alice, bob = await a_user("alice"), await a_user("bob")
    host = Octomate()
    key = ThreadKey(
        channel_tentacle_id="codex", chat_type="thread", chat_id=str(uuid7())
    )
    original = await host.threads.ensure(key, native=True)
    for user in (alice, bob) if conflicting else (alice,):
        sender = await host.users.native_profile("codex", user.username)
        assert sender is not None
        await host.threads.record_native_prompt(
            key.address(sender.channel_user_id),
            message_id=str(uuid7()),
            text="A retained native prompt",
            sender=sender,
            timestamp=datetime.now(UTC),
        )
    claimed = await host.threads.ensure(key, native=True, owner_id=bob.id)
    assert claimed.id == original.id
    assert claimed.owner_id == bob.id
    with pytest.raises(PermissionError, match="another user"):
        await host.threads.ensure(key, native=True, owner_id=alice.id)


async def test_unowned_session_without_registered_attribution_accepts_caller(
    in_memory_engine: AsyncEngine,
) -> None:
    alice = await a_user("alice")
    host = Octomate()
    key = ThreadKey(
        channel_tentacle_id="codex", chat_type="thread", chat_id=str(uuid7())
    )
    await host.threads.record_native_prompt(
        key.address("unknown"),
        message_id=str(uuid7()),
        text="A prompt without registered ownership",
        sender=UserProfile(channel_user_id="unknown"),
        timestamp=datetime.now(UTC),
    )
    claimed = await host.threads.ensure(key, native=True, owner_id=alice.id)
    assert claimed.owner_id == alice.id
