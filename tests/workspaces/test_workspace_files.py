"""Workspace HTTP reads preserve ownership, habitat paths and existing storage."""

import asyncio
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock, Mock

import anyio
import httpx2
import pytest
from fastapi import WebSocket, WebSocketDisconnect
from pydantic import UUID7, JsonValue, SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.datastructures import QueryParams
from starlette.testclient import (
    TestClient,
    WebSocketDenialResponse,
    WebSocketTestSession,
)
from starlette.types import Message
from uuid_utils.compat import uuid7
from websockets.asyncio.client import ClientConnection

from octomate import Octomate
from octomate.auth import current_session
from octomate.config import OctomateConfig
from octomate.config.channels import FastapiChannelConfig
from octomate.config.habitat import HabitatConfig, SbxHabitatConfig
from octomate.database import async_session
from octomate.habitat import HabitatError, ManagedHabitat
from octomate.habitat.reh.client import RehClient, RpcValue, decode, encode
from octomate.managers.habitat import HabitatManager, HabitatPool
from octomate.schemas.auth import UserSession
from octomate.schemas.authorization import OAuthPrincipal
from octomate.schemas.files import File
from octomate.schemas.habitat import InvocationScope
from octomate.schemas.project import Project
from octomate.schemas.segments import FileSegment, HabitatFileData, TextSegment
from octomate.schemas.thread import Thread, ThreadKey, ThreadMessage
from octomate.schemas.user import HabitatPreferences, User, UserProfile
from octomate.schemas.volumes import Volume
from octomate.schemas.workspaces import Workspace
from octomate.tentacles.fastapi.base import FastapiTentacle
from octomate.workspaces import connect_workspace
from tests.support.agents import FakeAgent
from tests.support.managers import a_project
from tests.support.users import a_user, an_owned_profile, auth_config


@dataclass
class WorkspaceClient:
    app: Octomate
    user: User
    thread: Thread
    project: Project
    manager: HabitatManager
    root: Path
    http: TestClient
    remote: bool
    principal: OAuthPrincipal

    @property
    def url(self) -> str:
        return f"/api/workspace/rpc?thread_id={self.thread.id}"

    @property
    def project_url(self) -> str:
        return f"/api/workspace/rpc?project_id={self.project.id}"

    @property
    def pool(self) -> HabitatPool:
        return self.manager.pool("native")

    async def select_habitat(self, name: str, config: HabitatConfig) -> HabitatPool:
        pool = HabitatPool(
            name=name,
            config=config,
            nerve=self.app.nerves.events,
            volumes=self.app.volumes,
        )
        self.app.habitats.pools[name] = pool
        selected = HabitatPreferences(name=name, mode=config.modes[0])
        await self.app.users.update_preferences(
            self.user.id, {"agents": {"inkling": {"habitat": selected}}}
        )
        return pool

    def resource(
        self, path: str = "", volume_id: UUID7 | None = None
    ) -> dict[str, JsonValue]:
        return {
            "scheme": "vscode-remote",
            "authority": "octomate",
            "path": f"/{volume_id or self.project.volume_id}/{path}",
        }


@pytest.fixture(params=["native", "remote"])
async def workspace_client(
    request: pytest.FixtureRequest, in_memory_engine: AsyncEngine, tmp_path: Path
) -> AsyncIterator[WorkspaceClient]:
    remote = request.param == "remote"
    app = Octomate(config=OctomateConfig(auth=auth_config()))
    user = await a_user()
    profile = an_owned_profile(user=user)
    principal = OAuthPrincipal(
        grant_id=uuid7(),
        client_id=uuid7(),
        user_id=user.id,
        resource="http://octomate/api",
        scopes=["api:read", "api:write"],
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    app.dependency_overrides[current_session] = lambda: principal
    guest = tmp_path / "guest"
    root = (
        guest / "volumes/project"
        if remote
        else app.volumes.owner_root(user.id) / "projects/project"
    )
    root.mkdir(parents=True)
    host = tmp_path / "host/project" if remote else root
    project = a_project(host, owner_id=user.id, name="project")
    async with async_session() as session:
        session.add_all([profile, project])
        await session.commit()
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id="im",
            chat_type="thread",
            chat_id="chat",
            channel_thread_id="thread",
        ),
        owner_id=user.id,
        project=project,
    )
    async with async_session() as session:
        session.add(
            ThreadMessage(
                thread_id=thread.id,
                direction="inbound",
                actor_kind="human",
                sender_id=profile.id,
            )
        )
        await session.commit()
    agent = FakeAgent(octomate=app)
    manager = app.habitats
    if remote:
        manager.pools["native"] = replace(
            manager.pool("native"),
            config=SbxHabitatConfig(image="sandbox@sha256:" + "a" * 64),
        )
    app.connect(agent)
    conversation = await app.conversations.ensure(thread.id, agent_tentacle_id=agent.id)
    residence = manager.pool("native").residence(
        InvocationScope(
            user_id=user.id, conversation_id=conversation.id, thread_id=thread.id
        ),
    )

    if remote:
        assert isinstance(residence.habitat, ManagedHabitat)
        residence.habitat.host_path = host.parent
        residence.habitat.mounts["home"] = PurePosixPath("/volumes/profiles/sbx")
        (guest / "volumes/profiles/sbx").mkdir(parents=True)

        async def prepare(*volumes: Volume) -> None:
            for volume in volumes:
                if volume.usage is None:
                    residence.habitat.mounts["working"][volume.id] = PurePosixPath(
                        "/volumes/project"
                    )

        residence.habitat.prepare = AsyncMock(side_effect=prepare)
        residence.habitat.stop = AsyncMock()
        residence.habitat.mounts["working"][project.volume_id] = PurePosixPath(
            "/volumes/project"
        )

    async def call(channel: str, command: str, args: RpcValue) -> RpcValue:
        if channel == "remoteextensionsenvironment" and command == "getEnvironmentData":
            assert remote
            return {"pid": 123, "os": 3, "arch": "arm64"}
        assert channel == "remoteFilesystem"
        assert isinstance(args, list)
        if command == "open":
            resource = args[0]
            assert isinstance(resource, dict)
            path = resource["path"]
            assert isinstance(path, str)
            target = guest / path.removeprefix("/") if remote else Path(path)
            return os.open(target, os.O_RDONLY)
        if command == "read":
            descriptor, position, length = args
            assert isinstance(descriptor, int)
            assert isinstance(position, int)
            assert isinstance(length, int)
            content = os.pread(descriptor, length, position)
            return [content, len(content)]
        if command == "close":
            descriptor = args[0]
            assert isinstance(descriptor, int)
            os.close(descriptor)
            return None
        resource = args[0]
        assert isinstance(resource, dict)
        path = resource["path"]
        assert isinstance(path, str)
        target = guest / path.removeprefix("/") if remote else Path(path)
        match command:
            case "realpath":
                resolved = target.resolve(strict=True)
                return (
                    "/" + str(resolved.relative_to(guest)) if remote else str(resolved)
                )
            case "stat":
                info = target.stat()
                return {
                    "type": (2 if target.is_dir() else 1)
                    | (64 if target.is_symlink() else 0),
                    "size": info.st_size,
                    "ctime": 0,
                    "mtime": 0,
                    "permissions": 6 if not info.st_mode & 0o222 else None,
                }
            case "readdir":
                return [
                    [
                        child.name,
                        (2 if child.is_dir() else 1)
                        | (64 if child.is_symlink() else 0),
                    ]
                    for child in target.iterdir()
                ]
            case "readFile":
                return await anyio.Path(target).read_bytes()
            case "writeFile":
                content = args[1]
                options = args[2]
                assert isinstance(content, bytes)
                assert isinstance(options, dict)
                if target.exists() and not options["overwrite"]:
                    raise FileExistsError(path)
                if not target.exists() and not options["create"]:
                    raise FileNotFoundError(path)
                await anyio.Path(target).write_bytes(content)
                return None
            case _:
                raise ValueError(f"Unexpected filesystem operation: {command}")

    rpc = RehClient(
        AsyncMock(spec=ClientConnection), max_message_bytes=16 * 1024 * 1024
    )
    rpc.call = AsyncMock(side_effect=call)
    residence.habitat.rpc = AsyncMock(return_value=rpc)
    client = TestClient(app, base_url="http://octomate")
    try:
        yield WorkspaceClient(
            app,
            user,
            thread,
            project,
            manager,
            root,
            client,
            remote,
            principal,
        )
    finally:
        await manager.close()
        client.close()


def send(
    socket: WebSocketTestSession,
    request_id: int,
    command: str,
    args: RpcValue = None,
    *,
    channel: str = "remoteFilesystem",
) -> None:
    socket.send_bytes(encode([100, request_id, channel, command]) + encode(args))


def receive(socket: WebSocketTestSession) -> tuple[RpcValue, RpcValue]:
    frame = socket.receive_bytes()
    header, offset = decode(frame)
    body, end = decode(frame, offset)
    assert end == len(frame)
    return header, body


async def test_download_resolves_the_recorded_live_file_only_for_its_owner(
    workspace_client: WorkspaceClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = workspace_client
    path = c.root / "report.pdf"
    path.write_bytes(b"original")
    source = HabitatFileData(
        thread_id=c.thread.id,
        volume_id=c.project.volume_id,
        relative_path=PurePosixPath(path.name),
    )
    message = await c.app.threads.record_outbound(
        c.thread,
        agent_tentacle_id="retired",
        segments=[TextSegment(data={"text": "report"}), FileSegment(data=source)],
        sender=UserProfile(channel_user_id="bot", name="Bot"),
    )
    url = f"/api/files/messages/{message.id}"
    data = bytes(range(256)) * 4097
    path.write_bytes(data)
    c.app.tentacles.pop("inkling")
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=c.app), base_url="http://octomate"
    ) as client:
        response = await client.get(f"{url}/1/content")
        assert response.status_code == 200, response.text[:200]
        assert response.content == data
        assert response.headers["content-length"] == str(len(data))
        assert response.headers["content-type"] == "application/pdf"
        assert response.headers["content-disposition"].endswith("''report.pdf")
        if c.remote:
            assert not (await c.project.volume).path.exists()
        mounts = c.pool.residences[c.user.id].habitat.mounts
        assert mounts["tmp"] is None
        assert not mounts["attachments"]
        assert not mounts["environments"]
        assert (await client.get(f"{url}/0/content")).status_code == 404
        assert (await client.get(f"{url}/2/content")).status_code == 404
        assert (await client.get(f"{url}/-1/content")).status_code == 422
        path.unlink()
        if c.remote:
            # REH uses a shell realpath for missing files. The fixture only serves filesystem RPC.
            monkeypatch.setattr(
                "octomate.habitat.base.Workspace.realpath",
                AsyncMock(return_value="/volumes/project/report.pdf"),
            )
        assert (await client.get(f"{url}/1/content")).status_code == 404
        outside = c.root.parent / "private"
        outside.write_bytes(b"private")
        path.symlink_to(outside)
        assert (await client.get(f"{url}/1/content")).status_code == 404
        path.unlink()
        path.write_bytes(b"private")
        other = await a_user("other")
        c.principal.user_id = other.id
        assert (await client.get(f"{url}/1/content")).status_code == 404
        c.principal.user_id = c.user.id
        c.app.habitats.pools.clear()
        assert (await client.get(f"{url}/1/content")).status_code == 409


@pytest.mark.parametrize("workspace_client", ["native"], indirect=True)
async def test_download_holds_an_active_chat_volume_without_reopening_expired_storage(
    workspace_client: WorkspaceClient,
) -> None:
    c = workspace_client
    volume = await c.app.volumes.tree(c.user.id, c.thread.id)
    async with volume() as root:
        path = root / "output.txt"
        path.write_text("active")
        async with c.manager.acquire(volume):
            assert volume.storage.uses == 2
        assert path.read_text() == "active"
    root.mkdir()
    path.write_text("abandoned")
    with pytest.raises(FileNotFoundError):
        async with c.manager.acquire(volume):
            pytest.fail("A download revived an expired workspace")
    assert path.read_text() == "abandoned"
    assert volume.storage.uses == 0


@pytest.mark.parametrize("workspace_client", ["native"], indirect=True)
async def test_download_uses_only_the_selected_volume_without_preparing_checkouts(
    workspace_client: WorkspaceClient,
) -> None:
    c = workspace_client
    additional = await c.app.projects.create(c.user.id, name="additional")
    thread = await c.app.threads.ensure(
        c.thread.key.model_copy(update={"chat_id": "worktree"}),
        owner_id=c.user.id,
        project=c.project,
        additional_projects=[additional],
        worktree=True,
    )
    original = await c.app.threads.get(c.thread.id)
    assert original is not None
    await c.app.threads.store_messages(
        [
            ThreadMessage(
                thread_id=thread.id,
                direction="inbound",
                actor_kind="human",
                sender_id=original.messages[0].sender_id,
            )
        ],
        thread,
    )
    tmp = await c.app.volumes.slot(c.user.id, "tmp")
    path = tmp.path / str(thread.id) / "result.txt"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"temporary")
    source = HabitatFileData(
        thread_id=thread.id,
        volume_id=tmp.id,
        relative_path=PurePosixPath(str(thread.id), path.name),
    )
    async with c.app.files.open_attachment(
        source, owner_id=c.user.id, workspaces=c.app.workspaces
    ) as file:
        assert tmp.storage.uses == 1
        assert b"".join([chunk async for chunk in file.chunks]) == b"temporary"
    assert tmp.storage.uses == 0
    assert not c.pool.residences[c.user.id].habitat.mounts["working"]
    with pytest.raises(PermissionError):
        async with c.app.files.open_attachment(
            replace(source, thread_id=c.thread.id),
            owner_id=c.user.id,
            workspaces=c.app.workspaces,
        ):
            pytest.fail("Another thread accessed the temporary file")

    checkout = PurePosixPath(".worktrees", str(thread.id), "result.txt")
    report = replace(source, volume_id=additional.volume_id, relative_path=checkout)
    volume = await additional.volume
    with pytest.raises(FileNotFoundError):
        async with c.app.files.open_attachment(
            report, owner_id=c.user.id, workspaces=c.app.workspaces
        ):
            pytest.fail("A missing checkout was readable")
    assert not (volume.path / ".worktrees").exists()
    (volume.path / checkout).parent.mkdir(parents=True)
    (volume.path / checkout).write_bytes(b"additional")
    async with c.app.files.open_attachment(
        report, owner_id=c.user.id, workspaces=c.app.workspaces
    ) as file:
        assert b"".join([chunk async for chunk in file.chunks]) == b"additional"
    assert not (c.root / ".worktrees").exists()
    for invalid in (
        replace(report, relative_path=PurePosixPath("result.txt")),
        replace(report, thread_id=c.thread.id),
    ):
        with pytest.raises(PermissionError):
            async with c.app.files.open_attachment(
                invalid, owner_id=c.user.id, workspaces=c.app.workspaces
            ):
                pytest.fail("A file outside the selected checkout was readable")


async def test_editor_target_uses_primary_habitat_directory(
    workspace_client: WorkspaceClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = workspace_client
    path = f"/api/workspace/editor?thread_id={c.thread.id}"
    connect = Mock(wraps=c.app.workspaces.connect)
    monkeypatch.setattr(c.app.workspaces, "connect", connect)
    response = c.http.post(path)
    if not c.remote:
        assert response.status_code == 403
        assert response.json() == {
            "detail": "Remote editor access is disabled for this workspace."
        }
        connect.assert_not_called()
        return
    assert response.status_code == 200
    assert response.json() == {"directory": "/volumes/project", "os": "linux"}
    assert not c.pool.residences[c.user.id].connections


async def test_project_workspace_needs_no_thread(
    workspace_client: WorkspaceClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = workspace_client
    lookup = AsyncMock(side_effect=AssertionError("Unexpected thread lookup"))
    monkeypatch.setattr(c.app.threads, "get", lookup)
    (c.root / "readme").write_bytes(b"project")
    with c.http.websocket_connect(c.project_url) as socket:
        assert receive(socket) == ([200], None)
        send(socket, 1, "roots", channel="workspace")
        assert receive(socket) == (
            [201, 1],
            [
                {
                    **c.resource(),
                    "path": f"/{c.project.volume_id}",
                    "name": c.project.name,
                }
            ],
        )
        send(socket, 2, "readFile", [c.resource("readme")])
        assert receive(socket) == ([201, 2], b"project")
    lookup.assert_not_awaited()


@pytest.mark.parametrize("route", ["rpc", "editor", "ssh"])
async def test_workspace_requires_one_target(
    workspace_client: WorkspaceClient, route: str
) -> None:
    c = workspace_client
    c.principal.scopes.append("habitat:ssh")
    thread = f"thread_id={c.thread.id}"
    project = f"project_id={c.project.id}"
    for query in (
        "",
        f"{thread}&{project}",
        f"{thread}&{thread}",
        f"{project}&{project}",
        f"{thread}&unexpected=1",
    ):
        url = f"/api/workspace/{route}?{query}"
        if route == "editor":
            assert c.http.post(url).status_code == 422
            continue
        if route == "ssh" and "thread_id" not in query:
            with (
                pytest.raises(WebSocketDisconnect) as closed,
                c.http.websocket_connect(url),
            ):
                pass
            assert closed.value.code == 1008
            continue
        with (
            pytest.raises(WebSocketDenialResponse) as error,
            c.http.websocket_connect(url),
        ):
            pass
        assert error.value.status_code == 422


async def test_workspace_rejects_invalid_target(
    workspace_client: WorkspaceClient,
) -> None:
    c = workspace_client
    for query in ("thread_id=bad", "project_id=bad"):
        with (
            pytest.raises(WebSocketDisconnect) as closed,
            c.http.websocket_connect(f"/api/workspace/rpc?{query}"),
        ):
            pass
        assert closed.value.code == 1008
    with (
        pytest.raises(WebSocketDenialResponse) as error,
        c.http.websocket_connect(f"/api/workspace/rpc?other={c.project.id}"),
    ):
        pass
    assert error.value.status_code == 422
    assert (
        c.http.post(f"/api/workspace/editor?project_id={c.project.id}").status_code
        == 422
    )


async def test_thread_workspace_rejects_stale_habitat(
    workspace_client: WorkspaceClient,
) -> None:
    c = workspace_client
    stale = HabitatPreferences(name="removed", mode="workspace")
    await c.app.users.update_preferences(
        c.user.id, {"agents": {"inkling": {"habitat": stale}}}
    )
    with c.http.websocket_connect(c.url) as socket:
        assert socket.receive()["code"] == 4410
    assert (
        c.http.post(f"/api/workspace/editor?thread_id={c.thread.id}").status_code == 409
    )


@pytest.mark.parametrize("project_first", [False, True])
async def test_mixed_workspace_sessions(
    workspace_client: WorkspaceClient, project_first: bool
) -> None:
    c = workspace_client
    thread: dict[str, JsonValue] = {"thread_id": str(c.thread.id)}
    project: dict[str, JsonValue] = {"project_id": str(c.project.id)}
    with c.http.websocket_connect(c.project_url if project_first else c.url) as socket:
        assert receive(socket) == ([200], None)
        invalid_targets: list[JsonValue] = [
            {},
            {**thread, **project},
            {"project_id": "bad"},
            None,
        ]
        for invalid in invalid_targets:
            socket.send_bytes(encode([104, 1]) + encode(invalid))
            header, error = receive(socket)
            assert header == [205, 1]
            assert isinstance(error, dict)
            assert error["code"] == "InvalidTarget"
        socket.send_bytes(encode([104, 2]) + encode({"project_id": str(uuid7())}))
        assert receive(socket)[0] == [205, 2]
        socket.send_bytes(
            encode([104, 3]) + encode(thread if project_first else project)
        )
        assert receive(socket) == ([200, 3], None)
        socket.send_bytes(encode([105, 0]) + encode(None))
        socket.send_bytes(encode([100, 1, "workspace", "roots", 3]) + encode(None))
        assert receive(socket)[0] == [201, 1]


async def test_project_workspace_uses_web_entry_and_saved_habitat(
    workspace_client: WorkspaceClient,
) -> None:
    c = workspace_client
    agent = FakeAgent(id="entry", octomate=c.app)
    c.app.connect(agent)
    c.app.connect(
        FastapiTentacle(
            "web",
            c.app,
            config=FastapiChannelConfig(agents=[agent.id]),
            managers=c.app.managers,
        )
    )
    stale = HabitatPreferences(name="removed", mode="workspace")
    await c.app.users.update_preferences(
        c.user.id, {"agents": {agent.id: {"habitat": stale}}}
    )
    with c.http.websocket_connect(c.project_url) as socket:
        assert socket.receive()["code"] == 4410
    await c.app.users.update_preferences(
        c.user.id, {"agent": "inkling", "agents": {agent.id: {"habitat": stale}}}
    )
    with c.http.websocket_connect(c.project_url) as socket:
        assert receive(socket) == ([200], None)


async def test_project_workspace_requires_enabled_project_and_owner(
    workspace_client: WorkspaceClient, tmp_path: Path
) -> None:
    c = workspace_client
    disabled = a_project(tmp_path / "disabled", owner_id=c.user.id, enabled=False)
    async with async_session() as session:
        session.add(disabled)
        await session.commit()
    with (
        pytest.raises(WebSocketDenialResponse) as error,
        c.http.websocket_connect(
            c.project_url, headers={"origin": "https://foreign.example"}
        ),
    ):
        pass
    assert error.value.status_code == 403
    with (
        pytest.raises(WebSocketDenialResponse) as error,
        c.http.websocket_connect(f"/api/workspace/rpc?project_id={disabled.id}"),
    ):
        pass
    assert error.value.status_code == 404
    c.principal.user_id = (await a_user("stranger")).id
    with (
        pytest.raises(WebSocketDenialResponse) as error,
        c.http.websocket_connect(c.project_url),
    ):
        pass
    assert error.value.status_code == 404


@pytest.mark.parametrize("browser", [False, True])
async def test_connection_serves_series_of_live_binary_operations(
    workspace_client: WorkspaceClient,
    browser: bool,
) -> None:
    c = workspace_client
    if browser:
        session = UserSession(
            user_id=c.user.id,
            access_token_hash=SecretStr("test-access-hash"),
            refresh_token_hash=SecretStr("test-refresh-hash"),
            access_expires_at=c.principal.expires_at,
            refresh_expires_at=c.principal.expires_at,
        )
        c.app.dependency_overrides[current_session] = lambda: session
    data = bytes(range(256))
    with c.http.websocket_connect(c.url) as socket:
        assert receive(socket) == ([200], None)
        send(socket, 1, "roots", channel="workspace")
        header, roots = receive(socket)
        assert header == [201, 1]
        assert isinstance(roots, list)
        assert len(roots) == 1
        resource = c.resource("report.bin")
        send(
            socket,
            2,
            "writeFile",
            [resource, data, {"create": True, "overwrite": False}],
        )
        assert receive(socket) == ([201, 2], None)
        send(socket, 3, "stat", [resource])
        header, info = receive(socket)
        assert header == [201, 3]
        assert isinstance(info, dict)
        assert info["size"] == 256
        assert info["workspacePath"] == (
            "/volumes/project/report.bin" if c.remote else str(c.root / "report.bin")
        )
        send(socket, 4, "readFile", [resource])
        assert receive(socket) == ([201, 4], data)
        send(socket, 5, "readdir", [c.resource()])
        header, entries = receive(socket)
        assert header == [201, 5]
        assert isinstance(entries, list)
        assert ["report.bin", 1] in entries
        (c.root / "report.bin").write_bytes(b"edited")
        send(socket, 6, "readFile", [resource])
        assert receive(socket) == ([201, 6], b"edited")
        (c.root / "report.bin").unlink()
        send(socket, 7, "readFile", [resource])
        assert receive(socket)[0] == [202, 7]
    async with async_session() as database:
        assert not await database.list(File)


@pytest.mark.parametrize("path", ["../outside", "nested/../../outside", "bad\x00name"])
async def test_connection_rejects_traversal(
    workspace_client: WorkspaceClient, path: str
) -> None:
    c = workspace_client
    with c.http.websocket_connect(c.url) as socket:
        receive(socket)
        send(socket, 1, "readFile", [c.resource(path)])
        assert receive(socket)[0] == [202, 1]
        send(socket, 2, "readFile", [c.resource("secret", uuid7())])
        assert receive(socket)[0] == [202, 2]


async def test_file_references_resolve_inside_selected_workspace(
    workspace_client: WorkspaceClient,
) -> None:
    c = workspace_client
    (c.root / "docs").mkdir()
    (c.root / "report.txt").write_text("report")
    (c.root / "escape").symlink_to(c.root.parent)
    with c.http.websocket_connect(c.url) as socket:
        receive(socket)
        for path, base in [
            ("report.txt", None),
            (
                "/volumes/project/report.txt"
                if c.remote
                else str(c.root / "report.txt"),
                None,
            ),
            ("../report.txt", c.resource("docs")),
        ]:
            send(socket, 1, "resolve", [path, base], channel="workspace")
            header, resource = receive(socket)
            assert header == [201, 1]
            assert isinstance(resource, dict)
            assert resource["path"] == c.resource("report.txt")["path"]
            send(socket, 2, "readFile", [resource])
            assert receive(socket) == ([201, 2], b"report")
        for path, base in [
            ("../outside", None),
            (str(c.root.parent / "outside"), None),
            ("escape", None),
            ("report.txt", c.resource("", uuid7())),
            ("missing.txt", None),
            ("bad\x00name", None),
        ]:
            send(socket, 3, "resolve", [path, base], channel="workspace")
            assert receive(socket)[0] == [202, 3]


async def test_read_write_symlink_and_overwrite_boundaries(
    workspace_client: WorkspaceClient,
) -> None:
    c = workspace_client
    outside = c.root.parent / "outside"
    outside.write_bytes(b"private")
    (c.root / "escape").symlink_to(outside)
    (c.root / "inside").write_bytes(b"original")
    (c.root / "link").symlink_to("inside")
    with c.http.websocket_connect(c.url) as socket:
        receive(socket)
        cases: list[tuple[int, str, RpcValue]] = [
            (1, "readFile", [c.resource("escape")]),
            (
                2,
                "writeFile",
                [c.resource("escape"), b"bad", {"create": True, "overwrite": True}],
            ),
            (
                3,
                "writeFile",
                [c.resource("inside"), b"bad", {"create": True, "overwrite": False}],
            ),
            (
                4,
                "writeFile",
                [c.resource("missing"), b"bad", {"create": False, "overwrite": True}],
            ),
        ]
        for request_id, command, args in cases:
            send(socket, request_id, command, args)
            assert receive(socket)[0] == [202, request_id]
        send(socket, 5, "readFile", [c.resource("link")])
        assert receive(socket) == ([201, 5], b"original")
    assert outside.read_bytes() == b"private"
    assert (c.root / "inside").read_bytes() == b"original"


@pytest.mark.parametrize("workspace_client", ["native"], indirect=True)
async def test_multiplexed_threads_keep_separate_roots_and_permissions(
    workspace_client: WorkspaceClient, tmp_path: Path
) -> None:
    c = workspace_client
    c.principal.scopes = ["api:read"]
    other_root = tmp_path / "other"
    other_root.mkdir()
    (other_root / "file").write_bytes(b"other")
    (c.root / "file").write_bytes(b"first")
    project = a_project(other_root, owner_id=c.user.id, name="other")
    async with async_session() as session:
        session.add(project)
        await session.commit()
    other = await c.app.threads.ensure(
        ThreadKey(channel_tentacle_id="im", chat_type="thread", chat_id="other"),
        owner_id=c.user.id,
        project=project,
    )
    first = await c.app.threads.get(c.thread.id)
    assert first is not None
    await c.app.threads.store_messages(
        [
            ThreadMessage(
                thread_id=other.id,
                direction="inbound",
                actor_kind="human",
                sender_id=first.messages[0].sender_id,
            )
        ],
        other,
    )
    await c.app.conversations.ensure(
        other.id, agent_tentacle_id=next(iter(c.app.agents))
    )
    file = c.resource("file", project.volume_id)
    with c.http.websocket_connect(c.url) as socket:
        assert receive(socket) == ([200], None)
        socket.send_bytes(encode([104, 1]) + encode({"thread_id": str(other.id)}))
        assert receive(socket) == ([200, 1], None)
        socket.send_bytes(
            encode([100, 1, "remoteFilesystem", "readFile", 1])
            + encode([c.resource("file")])
        )
        header, error = receive(socket)
        assert header == [202, 1]
        assert isinstance(error, dict)
        assert error["code"] == "NoPermissions"
        socket.send_bytes(
            encode([100, 2, "remoteFilesystem", "writeFile", 1])
            + encode([file, b"changed", {"create": True, "overwrite": True}])
        )
        header, error = receive(socket)
        assert header == [202, 2]
        assert isinstance(error, dict)
        assert error["code"] == "NoPermissions"
        send(socket, 3, "readFile", [c.resource("file")])
        assert receive(socket) == ([201, 3], b"first")
        socket.send_bytes(encode([105, 0]) + encode(None))
        socket.send_bytes(
            encode([100, 4, "remoteFilesystem", "readFile", 1]) + encode([file])
        )
        assert receive(socket) == ([201, 4], b"other")
    assert not c.pool.residences[c.user.id].connections


async def test_attachment_rechecks_ownership_and_habitat_without_closing_socket(
    workspace_client: WorkspaceClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = workspace_client
    target = await c.app.threads.get(c.thread.id, with_messages=False)
    assert target is not None
    target.owner_id = uuid7()
    native_config = c.pool.config
    c.app.habitats.pools["other"] = replace(c.pool, name="other")
    agent = FakeAgent(id="other", octomate=c.app)
    c.app.connect(agent)
    await c.app.users.update_preferences(
        c.user.id,
        {
            "agents": {
                agent.id: {
                    "habitat": HabitatPreferences(
                        name="other", mode=native_config.modes[0]
                    )
                }
            }
        },
    )
    with c.http.websocket_connect(c.url) as socket:
        assert receive(socket) == ([200], None)
        lookup = AsyncMock(return_value=target)
        monkeypatch.setattr(c.app.threads, "get", lookup)
        socket.send_bytes(encode([104, 1]) + encode({"thread_id": str(target.id)}))
        header, error = receive(socket)
        assert header == [205, 1]
        assert isinstance(error, dict)
        assert error["code"] == "NoPermissions"
        lookup.assert_awaited_once_with(
            target.id, with_messages=False, user_id=c.user.id
        )
        target.owner_id = c.user.id
        target.conversations[-1].agent_tentacle_id = "other"
        socket.send_bytes(encode([104, 2]) + encode({"thread_id": str(target.id)}))
        header, error = receive(socket)
        assert header == [205, 2]
        assert isinstance(error, dict)
        assert error["code"] == "DifferentHabitat"
        send(socket, 1, "roots", channel="workspace")
        assert receive(socket)[0] == [201, 1]


async def test_scope_owner_and_origin_required(
    workspace_client: WorkspaceClient,
) -> None:
    c = workspace_client
    editor = f"/api/workspace/editor?thread_id={c.thread.id}"
    c.principal.scopes = ["api:write"]
    assert c.http.post(editor).status_code == 403
    with (
        pytest.raises(WebSocketDenialResponse) as error,
        c.http.websocket_connect(c.url),
    ):
        pass
    assert error.value.status_code == 403
    c.principal.scopes.append("api:read")
    with (
        pytest.raises(WebSocketDenialResponse) as error,
        c.http.websocket_connect(c.url, headers={"origin": "https://foreign.example"}),
    ):
        pass
    assert error.value.status_code == 403
    stranger = await a_user("stranger")
    c.principal.user_id = stranger.id
    assert c.http.post(editor).status_code == 404
    with (
        pytest.raises(WebSocketDenialResponse) as error,
        c.http.websocket_connect(c.url),
    ):
        pass
    assert error.value.status_code == 404


@pytest.mark.parametrize(
    ("native", "reason"),
    [
        (False, "This thread has no workspace agent."),
        (True, "Files from external sessions are not available in Trunkline."),
    ],
)
async def test_thread_without_workspace_explains_why(
    workspace_client: WorkspaceClient, native: bool, reason: str
) -> None:
    c = workspace_client
    thread = await c.app.threads.ensure(
        ThreadKey(channel_tentacle_id="im", chat_type="thread", chat_id="other"),
        owner_id=c.user.id,
        native=native,
    )
    original = await c.app.threads.get(c.thread.id, with_messages=True)
    assert original is not None
    await c.app.threads.store_messages(
        [
            ThreadMessage(
                thread_id=thread.id,
                direction="inbound",
                actor_kind="human",
                sender_id=original.messages[0].sender_id,
            )
        ],
        thread,
    )
    with c.http.websocket_connect(
        f"/api/workspace/rpc?thread_id={thread.id}"
    ) as socket:
        assert socket.receive() == {
            "type": "websocket.close",
            "code": 4409,
            "reason": reason,
        }


async def test_workspace_agent_unavailable(workspace_client: WorkspaceClient) -> None:
    c = workspace_client
    c.app.tentacles.pop("inkling")
    with c.http.websocket_connect(c.url) as socket:
        assert socket.receive() == {
            "type": "websocket.close",
            "code": 4410,
            "reason": "The workspace agent for this thread is unavailable.",
        }


async def test_cold_connection_reuses_habitat_and_balances_uses(
    workspace_client: WorkspaceClient,
) -> None:
    c = workspace_client
    residence = c.pool.residences.get(c.user.id)
    async with c.app.workspaces.connect("native", c.thread, c.user.id) as workspace:
        volume = workspace.storage.volume
        assert (
            workspace.habitat.mounts["working"][volume.id]
            == workspace.mounts[volume.id].root
        )
        assert volume.storage.uses == 1
        if residence is not None:
            assert residence.status.phase == "ready"
            assert len(residence.connections) == 1
            assert not residence.invocations
            assert not residence.conversations
            assert residence.idle is None
        async with c.app.workspaces.connect("native", c.thread, c.user.id) as peer:
            assert peer.storage.volume.storage.uses == 2
            if residence is not None:
                assert peer.habitat is workspace.habitat
                await c.pool.stop(residence)
                assert residence.status.phase == "ready"
                assert len(residence.connections) == 2
        assert volume.storage.uses == 1
        if residence is not None:
            assert residence.idle is None
    assert volume.storage.uses == 0
    if residence is not None:
        assert not residence.connections
        first_timer = residence.idle
        assert first_timer is not None
        async with c.app.workspaces.connect("native", c.thread, c.user.id):
            assert first_timer.cancelled()
            assert residence.idle is None
        await c.pool.stop(residence)
        assert residence.status.phase == "stopped"
        async with c.app.workspaces.connect("native", c.thread, c.user.id):
            assert residence.status.phase == "ready"


@pytest.mark.parametrize("workspace_client", ["remote"], indirect=True)
async def test_stdio_holds_the_owners_guest_worktree(
    workspace_client: WorkspaceClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = workspace_client
    thread = await c.app.threads.ensure(
        c.thread.key.model_copy(update={"chat_id": "worktree"}),
        owner_id=c.user.id,
        project=c.project,
        worktree=True,
    )
    residence = c.pool.residences[c.user.id]
    process = AsyncMock()
    launch = Mock(return_value=process)
    monkeypatch.setattr(residence.habitat, "bootstrap", launch)
    monkeypatch.setattr(c.app.workspaces, "worktree", AsyncMock())
    with pytest.raises(PermissionError, match="owner"):
        async with c.app.workspaces.connect_stdio("native", thread, uuid7(), "cat"):
            pytest.fail("Another user opened the workspace")
    launch.assert_not_called()
    with anyio.CancelScope() as scope:
        async with c.app.workspaces.connect_stdio(
            "native", thread, c.user.id, "cat"
        ) as stream:
            launch.assert_called_once_with(
                "cat",
                workdir=f"/volumes/project/.worktrees/{thread.id}",
                env={"HOME": str(residence.habitat.mounts["home"])},
            )
            assert stream is process.__aenter__.return_value
            assert len(residence.connections) == 1
            scope.cancel()
            await anyio.sleep_forever()
    assert scope.cancelled_caught
    process.__aexit__.assert_awaited_once()
    assert not residence.connections


@pytest.mark.parametrize("workspace_client", ["native"], indirect=True)
async def test_stdio_refuses_native_execution(
    workspace_client: WorkspaceClient,
) -> None:
    c = workspace_client
    with pytest.raises(HabitatError, match="managed habitat"):
        async with c.app.workspaces.connect_stdio("native", c.thread, c.user.id, "cat"):
            pytest.fail("Native execution was allowed")


async def test_agent_and_connection_keep_each_other_warm(
    workspace_client: WorkspaceClient,
) -> None:
    c = workspace_client
    scope = InvocationScope(
        user_id=c.user.id, thread_id=c.thread.id, conversation_id=uuid7()
    )
    async with c.pool.enter(scope, uuid7()) as residence:
        async with c.app.workspaces.connect("native", c.thread, c.user.id):
            assert len(residence.connections) == len(residence.invocations) == 1
        assert not residence.connections
        assert residence.idle is None
        await c.pool.stop(residence)
        assert residence.status.phase == "ready"
    assert residence.idle is not None


async def test_startup_failure_releases_storage(
    workspace_client: WorkspaceClient,
) -> None:
    c = workspace_client
    residence = c.pool.residences[c.user.id]
    residence.habitat.prepare = AsyncMock(side_effect=OSError("failed to start"))
    with pytest.raises(OSError, match="failed to start"):
        async with c.app.workspaces.connect("native", c.thread, c.user.id):
            pytest.fail("Failed habitat must not connect")
    assert not residence.connections
    assert residence.status.phase == "failed"
    volume = await c.app.volumes.get(c.user.id, c.project.volume_id)
    assert volume is not None
    assert volume.storage.uses == 0


@pytest.mark.parametrize("cancel_request", [False, True])
async def test_concurrent_calls_and_cancellation(
    workspace_client: WorkspaceClient,
    monkeypatch: pytest.MonkeyPatch,
    cancel_request: bool,
) -> None:
    c = workspace_client
    async with c.app.workspaces.connect("native", c.thread, c.user.id) as workspace:
        filesystem = await workspace.filesystem()
        started, cancelled = asyncio.Event(), asyncio.Event()
        socket = AsyncMock(spec=WebSocket)
        original = filesystem.call

        async def call(command: str, args: RpcValue) -> RpcValue:
            if command == "slow":
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            return await original(command, args)

        filesystem.call = call
        monkeypatch.setattr(Workspace, "filesystem", AsyncMock(return_value=filesystem))
        inbound: asyncio.Queue[Message] = asyncio.Queue()
        socket.receive.side_effect = inbound.get
        completed = asyncio.Event()

        async def sent(frame: bytes) -> None:
            if decode(frame)[0] == [201, 2]:
                completed.set()

        socket.send_bytes.side_effect = sent
        socket.headers = {}
        socket.query_params = QueryParams(thread_id=str(c.thread.id))
        async with asyncio.TaskGroup() as tasks:
            task = tasks.create_task(
                connect_workspace(
                    socket,
                    c.user,
                    c.app.workspaces,
                    c.app.users,
                    c.app.habitats,
                    c.app.agents,
                    c.app.channels,
                    c.principal,
                    thread_id=c.thread.id,
                )
            )
            await inbound.put(
                {
                    "type": "websocket.receive",
                    "bytes": encode([100, 1, "remoteFilesystem", "slow"])
                    + encode(None),
                }
            )
            await started.wait()
            await inbound.put(
                {
                    "type": "websocket.receive",
                    "bytes": encode([100, 2, "workspace", "roots"]) + encode(None),
                }
            )
            if cancel_request:
                await inbound.put(
                    {
                        "type": "websocket.receive",
                        "bytes": encode([101, 1]) + encode(None),
                    }
                )
                await asyncio.wait_for(cancelled.wait(), 1)
            await asyncio.wait_for(completed.wait(), 1)
            await inbound.put({"type": "websocket.disconnect", "code": 1000})
            await task
        frames = [decode(item.args[0])[0] for item in socket.send_bytes.call_args_list]
        assert frames == [[200], [201, 2]]
        assert cancelled.is_set()


async def test_disconnect_during_cold_start_releases_connection(
    workspace_client: WorkspaceClient,
) -> None:
    c = workspace_client
    residence = c.pool.residences[c.user.id]
    started = asyncio.Event()

    async def prepare(*volumes: Volume) -> None:
        started.set()
        await asyncio.Event().wait()

    residence.habitat.prepare = AsyncMock(side_effect=prepare)
    inbound: asyncio.Queue[Message] = asyncio.Queue()
    await inbound.put({"type": "websocket.connect"})
    outbound = AsyncMock()
    socket = WebSocket(
        {
            "type": "websocket",
            "scheme": "ws",
            "path": "/api/workspace/rpc",
            "headers": [],
            "query_string": f"thread_id={c.thread.id}".encode(),
            "server": ("octomate", 80),
        },
        inbound.get,
        outbound,
    )
    async with asyncio.TaskGroup() as tasks:
        task = tasks.create_task(
            connect_workspace(
                socket,
                c.user,
                c.app.workspaces,
                c.app.users,
                c.app.habitats,
                c.app.agents,
                c.app.channels,
                c.principal,
                thread_id=c.thread.id,
            )
        )
        await asyncio.wait_for(started.wait(), 2)
        await inbound.put({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(task, 2)
    assert not residence.connections
    assert not residence.invocations
    assert not residence.needs_cleanup
    volume = await c.app.volumes.get(c.user.id, c.project.volume_id)
    assert volume is not None
    assert volume.storage.uses == 0


async def test_worktree_filesystem_uses_checkout_root(
    workspace_client: WorkspaceClient,
) -> None:
    c = workspace_client
    async with c.app.workspaces.connect("native", c.thread, c.user.id) as workspace:
        checkout = c.root / ".worktrees" / str(c.thread.id)
        checkout.mkdir(parents=True)
        (checkout / "file").write_bytes(b"checkout")
        (c.root / "file").write_bytes(b"main")
        (checkout / "escape").symlink_to("../../file")
        filesystem = await replace(
            workspace, storage=replace(workspace.storage, worktree=True)
        ).filesystem()
        assert await filesystem.call("readFile", [c.resource("file")]) == b"checkout"
        reference = await filesystem.reference(["file", None])
        assert reference.path == c.resource("file")["path"]
        with pytest.raises(PermissionError):
            await filesystem.call("readFile", [c.resource("escape")])
        with pytest.raises(PermissionError):
            await filesystem.reference(["../../../file", None])


async def test_additional_projects_are_selected_once_per_connection(
    workspace_client: WorkspaceClient,
) -> None:
    c = workspace_client
    host = (
        c.pool.residences[c.user.id].habitat.host_path / "extra"
        if c.remote
        else c.root.parent / "extra"
    )
    extra = a_project(host, owner_id=c.user.id, name="extra")
    guest = c.root.parent / "extra"
    guest.mkdir()
    (guest / "file").write_bytes(b"extra")
    async with async_session() as session:
        session.add(extra)
        await session.commit()
    async with c.app.workspaces.connect("native", c.thread, c.user.id) as workspace:
        filesystem = await workspace.filesystem()
        with pytest.raises(PermissionError):
            await filesystem.call("readFile", [c.resource("file", extra.volume_id)])
    thread = await c.app.threads.set_additional_projects(c.thread, [extra])
    async with c.app.workspaces.connect("native", thread, c.user.id) as workspace:
        filesystem = await workspace.filesystem()
        assert (
            await filesystem.call("readFile", [c.resource("file", extra.volume_id)])
            == b"extra"
        )
        reference = await filesystem.reference(
            ["file", c.resource("", extra.volume_id)]
        )
        assert reference.path == c.resource("file", extra.volume_id)["path"]


@pytest.mark.parametrize("project", [False, True])
async def test_read_only_connection_denies_writes_and_remains_usable(
    workspace_client: WorkspaceClient,
    project: bool,
) -> None:
    c = workspace_client
    c.principal.scopes = ["api:read"]
    (c.root / "file").write_bytes(b"original")
    with c.http.websocket_connect(c.project_url if project else c.url) as socket:
        assert receive(socket) == ([200], None)
        send(socket, 1, "roots", channel="workspace")
        assert receive(socket)[0] == [201, 1]
        send(socket, 2, "stat", [c.resource("file")])
        assert receive(socket)[0] == [201, 2]
        send(socket, 3, "readdir", [c.resource()])
        assert receive(socket)[0] == [201, 3]
        for request_id, path in [(4, "file"), (5, "new")]:
            send(
                socket,
                request_id,
                "writeFile",
                [c.resource(path), b"denied", {"create": True, "overwrite": True}],
            )
            header, error = receive(socket)
            assert header == [202, request_id]
            assert isinstance(error, dict)
            assert error["name"] == "NoPermissions (FileSystemError)"
        send(socket, 6, "readFile", [c.resource("file")])
        assert receive(socket) == ([201, 6], b"original")
    assert (c.root / "file").read_bytes() == b"original"
    assert not (c.root / "new").exists()
