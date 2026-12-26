import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock

import httpx2
import pytest
from fastapi import WebSocket
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.auth import current_user
from octomate.config import OctomateConfig
from octomate.config.habitat import (
    NativeHabitatConfig,
    SbxHabitatConfig,
    SrtHabitatConfig,
)
from octomate.events import wire_event_adapter
from octomate.habitat import HabitatError
from octomate.habitat.sbx import SbxHabitat
from octomate.schemas.habitat import InvocationScope
from octomate.schemas.user import User
from tests.channels.trunkline.test_web_app import ConsoleSocket
from tests.habitat.test_contracts import IMAGE
from tests.support.users import auth_config


@pytest.fixture
def owner() -> User:
    return User(username="alice")


@pytest.fixture
def app(owner: User) -> Octomate:
    host = Octomate(
        config=OctomateConfig(
            auth=auth_config(),
            habitats={
                "native": NativeHabitatConfig(),
                "workspace": SrtHabitatConfig(reh_dir=Path("/runtime")),
                "sandbox": SbxHabitatConfig(image=IMAGE),
                "other-sandbox": SbxHabitatConfig(image=IMAGE),
            },
        )
    )
    host.dependency_overrides[current_user] = lambda: owner
    return host


@pytest.fixture
async def client(app: Octomate) -> AsyncIterator[httpx2.AsyncClient]:
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://octomate"
    ) as client:
        yield client


async def test_snapshot_is_owner_scoped_and_does_not_create_residences(
    app: Octomate, owner: User, client: httpx2.AsyncClient
) -> None:
    manager = app.habitats["sandbox"]
    bob = InvocationScope(user_id=uuid7(), conversation_id=uuid7())
    manager.report(manager.residence(bob), "ready")
    response = await client.get(f"/api/habitats?user_id={bob.user_id}")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    statuses = response.json()
    assert [row["type"] for row in statuses] == [
        "native",
        "srt",
        "sbx",
        "sbx",
    ]
    assert all("provider" not in row for row in statuses)
    assert all(row["event"] is None for row in statuses)
    assert all(owner.id not in manager.residences for manager in app.habitats.values())
    assert list(app.tentacles) == []


async def test_anonymous_snapshot_and_stream_are_refused(
    app: Octomate, client: httpx2.AsyncClient
) -> None:
    app.dependency_overrides.clear()
    assert (await client.get("/api/habitats")).status_code == 401
    assert (await client.delete("/api/habitats/sandbox/runtime")).status_code == 401
    socket = ConsoleSocket(app, path="/api/habitats/live")
    response = await socket.outbound.get()
    assert response["type"] == "websocket.http.response.start"
    assert response["status"] == 401
    await socket.task
    assert not app.nerves.events.subscribers


async def test_release_removes_only_the_owners_named_sandbox_after_core_restart(
    app: Octomate,
    owner: User,
    client: httpx2.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    name = f"octomate-sandbox-{owner.id.hex}"
    other = uuid7()
    control = AsyncMock(
        side_effect=[f"{name}\noctomate-sandbox-{other.hex}\n".encode(), b"", b""]
    )
    monkeypatch.setattr(SbxHabitat, "control", control)
    response = await client.delete(f"/api/habitats/sandbox/runtime?user_id={other}")
    assert response.status_code == 200
    assert response.json()["phase"] == "stopped"
    assert response.json()["habitat"] == name
    control.assert_awaited_with("rm", "--force", name)
    assert (await client.delete("/api/habitats/sandbox/runtime")).status_code == 200
    assert control.await_count == 3
    assert not app.habitats["other-sandbox"].residences
    assert (await client.delete("/api/habitats/missing/runtime")).status_code == 404
    assert (await client.delete("/api/habitats/native/runtime")).status_code == 409


async def test_release_rejects_active_runs_and_connections_then_stops_workspace(
    app: Octomate,
    owner: User,
    client: httpx2.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = app.habitats["workspace"]
    scope = InvocationScope(user_id=owner.id, conversation_id=uuid7())
    residence = manager.residence(scope)
    stop = AsyncMock()
    monkeypatch.setattr(residence.habitat, "stop", stop)
    monkeypatch.setattr(residence.habitat, "prepare", AsyncMock())
    url = "/api/habitats/workspace/runtime"
    async with manager.enter(scope, uuid7()):
        assert (await client.delete(url)).status_code == 409
    residence.connections.add(uuid7())
    assert (await client.delete(url)).status_code == 409
    stop.assert_not_awaited()
    residence.connections.clear()
    assert (await client.delete(url)).json()["phase"] == "stopped"
    stop.assert_awaited_once()
    assert residence.idle is None


async def test_failed_removal_can_be_retried_without_startup(
    app: Octomate,
    owner: User,
    client: httpx2.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = app.habitats["sandbox"]
    scope = InvocationScope(user_id=owner.id, conversation_id=uuid7())
    residence = manager.residence(scope)
    manager.report(residence, "failed", error=HabitatError("Mounts differ"))
    remove = AsyncMock(side_effect=[HabitatError("Removal failed"), None])
    monkeypatch.setattr(SbxHabitat, "remove", remove)
    url = "/api/habitats/sandbox/runtime"
    response = await client.delete(url)
    assert response.status_code == 409
    assert response.json()["detail"] == "Removal failed"
    assert manager.status(scope).phase == "failed"
    assert (await client.delete(url)).json()["phase"] == "stopped"


async def test_named_updates_are_private_and_readers_do_not_own_invocations(
    app: Octomate, owner: User
) -> None:
    scope = InvocationScope(
        user_id=owner.id, conversation_id=uuid7(), thread_id=uuid7()
    )
    manager = app.habitats["sandbox"]
    residence = manager.residence(scope)
    invocations = {uuid7(), uuid7()}
    residence.invocations.update(invocations)
    manager.report(
        residence, "ready", scope=scope, invocation_id=next(iter(invocations))
    )
    other = app.habitats["other-sandbox"]
    bob = InvocationScope(user_id=uuid7(), conversation_id=uuid7())
    socket = ConsoleSocket(app, f"user_id={bob.user_id}", path="/api/habitats/live")
    assert (await socket.outbound.get())["type"] == "websocket.accept"
    assert socket.outbound.empty()
    other.report(other.residence(bob), "preparing")
    other.report(other.residence(scope), "preparing", scope=scope)
    update = await socket.outbound.get()
    assert update["type"] == "websocket.send"
    assert (
        wire_event_adapter.validate_json(update["text"])
        == other.residence(scope).status
    )
    await socket.leave()
    assert residence.invocations == invocations
    assert residence.status.phase == "ready"
    assert not app.nerves.events.subscribers
    assert socket.outbound.empty()


@pytest.mark.parametrize("during", ["handshake", "snapshot"])
async def test_subscription_precedes_snapshot_and_reconnect(
    app: Octomate,
    owner: User,
    client: httpx2.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    during: str,
) -> None:
    manager = app.habitats["workspace"]
    scope = InvocationScope(user_id=owner.id, conversation_id=uuid7())
    residence = manager.residence(scope)
    manager.report(residence, "preparing")
    accepting = WebSocket.accept

    async def accept(socket: WebSocket) -> None:
        await accepting(socket)
        if during == "handshake":
            manager.report(residence, "ready")

    monkeypatch.setattr(WebSocket, "accept", accept)
    socket = ConsoleSocket(app, path="/api/habitats/live")
    assert (await socket.outbound.get())["type"] == "websocket.accept"
    response = await client.get("/api/habitats")
    observed = next(row for row in response.json() if row["name"] == manager.name)
    assert observed["event"]["phase"] == (
        "ready" if during == "handshake" else "preparing"
    )
    if during == "snapshot":
        manager.report(residence, "ready")
    message = await socket.outbound.get()
    assert message["type"] == "websocket.send"
    assert wire_event_adapter.validate_json(message["text"]) == residence.status
    await socket.leave()
    monkeypatch.undo()
    manager.report(residence, "stopped")
    socket = ConsoleSocket(app, path="/api/habitats/live")
    assert (await socket.outbound.get())["type"] == "websocket.accept"
    response = await client.get("/api/habitats")
    observed = next(row for row in response.json() if row["name"] == manager.name)
    assert observed["event"] == residence.status.model_dump(mode="json")
    assert socket.outbound.empty()
    await socket.leave()


async def test_unexpected_startup_diagnostics_are_not_exposed(
    app: Octomate,
    owner: User,
    client: httpx2.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = app.habitats["workspace"]
    scope = InvocationScope(user_id=owner.id, conversation_id=uuid7())
    residence = manager.residence(scope)
    monkeypatch.setattr(
        residence.habitat,
        "prepare",
        AsyncMock(side_effect=RuntimeError("secret guest diagnostic")),
    )
    monkeypatch.setattr(residence.habitat, "stop", AsyncMock())
    with pytest.raises(RuntimeError, match="secret guest diagnostic"):
        async with manager.enter(scope, uuid7()):
            pytest.fail("Failed preparation dispatched an invocation")
    response = await client.get("/api/habitats")
    assert "secret guest diagnostic" not in response.text
    assert (
        next(row for row in response.json() if row["name"] == manager.name)["event"][
            "phase"
        ]
        == "failed"
    )
    assert "Habitat preparation failed" in response.text


async def test_slow_reader_disconnects_without_changing_runtime_state(
    app: Octomate, owner: User
) -> None:
    manager = app.habitats["workspace"]
    scope = InvocationScope(user_id=owner.id, conversation_id=uuid7())
    residence = manager.residence(scope)
    socket = ConsoleSocket(app, path="/api/habitats/live")
    assert (await socket.outbound.get())["type"] == "websocket.accept"
    # Fill the bounded subscription without yielding to its reader.
    for _ in range(257):
        manager.report(residence, "ready")
    while True:
        message = await asyncio.wait_for(socket.outbound.get(), 2)
        if message["type"] == "websocket.close":
            assert message["code"] == 1013
            break
    await socket.leave()
    assert residence.status.phase == "ready"
    assert not app.nerves.events.subscribers
