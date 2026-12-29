"""REST and MCP share the same project lifecycle and caller ownership."""

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import Mock

import httpx2
import pytest
from arcanus import Page, Relation
from fastmcp import Client
from fastmcp.client.transports import FastMCPTransport
from fastmcp.exceptions import ToolError
from pydantic import JsonValue, SecretStr
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import OctomateConfig
from octomate.database import async_session
from octomate.managers.gateway import OctomateSession
from octomate.mcp.projects import project_instructions
from octomate.schemas.project import Project, ProjectInfo, ProjectSummary
from octomate.schemas.thread import Thread, ThreadKey
from octomate.schemas.user import User
from octomate.schemas.volumes import Volume
from tests.channels.trunkline.test_oauth import NativeConnection
from tests.channels.trunkline.test_oauth import connected as connected
from tests.support.agents import FakeAgent
from tests.support.mcp import core_tool_server
from tests.support.users import a_api_key, a_user, an_owned_profile, auth_config
from tests.tools.test_mcp_serving import NATIVE, over, served


@dataclass
class Clients:
    app: Octomate
    user: User
    scope: OctomateSession
    http: httpx2.AsyncClient
    mcp: Client[FastMCPTransport]


@pytest.fixture
async def clients(in_memory_engine: AsyncEngine) -> AsyncIterator[Clients]:
    app = Octomate(config=OctomateConfig(auth=auth_config()))
    assert app.auth is not None
    user = User(
        username="alice",
        password_hash=await app.auth.hash_password(
            SecretStr("correct horse battery staple")
        ),
    )
    async with async_session() as session:
        session.add(user)
        await session.commit()
    scope = OctomateSession(
        channel_routes={},
        current_agent_id="test",
        files=app.files,
        projects=app.projects,
        threads=app.threads,
        users=app.users,
        nerves=app.nerves,
        user_profile=an_owned_profile(user=user),
    )
    async with (
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url="http://octomate",
            headers={"X-Octomate-Request": "1"},
        ) as http,
        Client(
            core_tool_server(scope, projects=app.projects, volumes=app.volumes)
        ) as mcp,
    ):
        login = await http.post(
            "/api/auth/login",
            json={
                "username": "alice",
                "password": "correct horse battery staple",
            },
        )
        assert login.status_code == 204
        yield Clients(app, user, scope, http, mcp)


async def test_project_metadata_is_shared_but_archival_is_owner_only(
    clients: Clients,
) -> None:
    created = await clients.http.post(
        "/api/projects", json={"name": "  notes  ", "description": "keep"}
    )
    assert created.status_code == 201, created.text
    info = ProjectInfo.model_validate(created.json())
    assert info.name == "notes"
    assert created.headers["cache-control"] == "no-store"
    result = await clients.mcp.call_tool("projects_get", {"project_id": str(info.id)})
    assert result.structured_content == ProjectSummary.model_validate(
        created.json()
    ).model_dump(mode="json")
    project = await clients.app.projects.get(clients.user.id, project_id=info.id)
    assert project is not None
    assert not (project.root / ".git").exists()
    (project.root / "uncommitted").write_text("keep")
    for update, expected_name, expected_description in (
        ({"name": "renamed"}, "renamed", "keep"),
        ({"description": "changed"}, "renamed", "changed"),
        ({}, "renamed", "changed"),
        ({"description": None}, "renamed", None),
    ):
        changed = await clients.mcp.call_tool(
            "projects_update", {"project_id": str(info.id), "body": update}
        )
        current = await clients.http.get(f"/api/projects/{info.id}")
        assert current.status_code == 200
        assert current.json()["name"] == expected_name
        assert current.json()["description"] == expected_description
        assert (
            ProjectSummary.model_validate(current.json()).model_dump(mode="json")
            == changed.structured_content
        )
        assert (project.root / "uncommitted").read_text() == "keep"
    assert current.json()["description"] is None
    assert current.json()["volume_id"] == str(info.volume_id)
    assert set(current.json()) == {"id", "volume_id", "name", "description", "enabled"}
    archived = await clients.http.patch(
        f"/api/projects/{info.id}", json={"enabled": False}
    )
    assert archived.status_code == 200
    assert (await clients.http.get("/api/projects", params={"enabled": "true"})).json()[
        "items"
    ] == []
    listing = await clients.mcp.call_tool("projects_list", {})
    page = Page[ProjectSummary].model_validate(listing.structured_content)
    assert page.items == ()
    assert page.total == 0
    for tool, arguments in (
        ("projects_get", {}),
        ("projects_update", {"body": {"name": "hidden"}}),
    ):
        with pytest.raises(ToolError, match="Project not found"):
            await clients.mcp.call_tool(tool, {"project_id": str(info.id), **arguments})
    assert (
        await clients.http.get(f"/api/projects/{info.id}")
    ).json() == archived.json()
    restored = await clients.http.patch(
        f"/api/projects/{info.id}", json={"enabled": True}
    )
    assert restored.status_code == 200
    result = await clients.mcp.call_tool("projects_get", {"project_id": str(info.id)})
    assert result.structured_content == ProjectSummary.model_validate(
        restored.json()
    ).model_dump(mode="json")
    assert (project.root / "uncommitted").read_text() == "keep"
    assert (await clients.http.delete(f"/api/projects/{info.id}")).status_code == 409
    assert (
        await clients.http.patch(f"/api/projects/{info.id}", json={"enabled": False})
    ).status_code == 200
    assert (await clients.http.delete(f"/api/projects/{info.id}")).status_code == 204
    assert (await clients.http.get(f"/api/projects/{info.id}")).status_code == 404
    assert not project.root.exists()
    async with async_session() as session:
        assert await session.get(Volume, info.volume_id) is None


async def test_archive_threads_covers_the_whole_primary_project(
    clients: Clients, in_memory_engine: AsyncEngine
) -> None:
    project = await clients.app.projects.create(clients.user.id, name="archive")
    other = await clients.app.projects.create(clients.user.id, name="other")
    for index in range(27):
        await clients.app.threads.ensure(
            ThreadKey(
                channel_tentacle_id="trunkline",
                chat_type="thread",
                chat_id=str(clients.user.id),
                channel_thread_id=f"item-{index}",
            ),
            owner_id=clients.user.id,
            project=project if index else other,
            additional_projects=[] if index else [project],
            native=index == 1,
        )
    path = f"/api/projects/{project.id}"
    queries = Mock()
    event.listen(in_memory_engine.sync_engine, "before_cursor_execute", queries)
    try:
        response = await clients.http.post(f"{path}/archive-threads")
    finally:
        event.remove(in_memory_engine.sync_engine, "before_cursor_execute", queries)
    assert response.status_code == 204
    assert not any("FROM threads" in call.args[2] for call in queries.call_args_list)
    [update] = [
        call
        for call in queries.call_args_list
        if call.args[2].startswith("UPDATE threads ")
    ]
    assert not update.args[5]  # executemany
    assert (await clients.http.get(path)).json()["enabled"] is True
    async with async_session() as session:
        rows = await session.list(Thread)
        assert len(rows) == 27
        for row in rows:
            assert row.status == (
                "archived" if row.project_id == project.id else "active"
            )


async def test_project_delete_protects_in_use_and_external_directories(
    clients: Clients, tmp_path: Path
) -> None:
    created = await clients.http.post("/api/projects", json={"name": "ephemeral-check"})
    assert created.status_code == 201
    info = ProjectInfo.model_validate(created.json())
    project = await clients.app.projects.get(clients.user.id, project_id=info.id)
    assert project is not None
    (project.root / "work.txt").write_text("active")
    thread = await clients.app.threads.ensure(
        ThreadKey(
            channel_tentacle_id="trunkline",
            chat_type="thread",
            chat_id=str(clients.user.id),
            channel_thread_id="delete-check",
        ),
        project=project,
        owner_id=clients.user.id,
    )
    assert (
        await clients.http.patch(f"/api/projects/{info.id}", json={"enabled": False})
    ).status_code == 200
    volume = await clients.app.volumes.resolve(await project.volume)
    async with async_session() as session:
        archived = await session.get(Thread, thread.id)
        assert archived is not None
        assert archived.status == "archived"
        assert archived.project_id == project.id
    async with volume():
        busy = await clients.http.delete(f"/api/projects/{info.id}")
        assert busy.status_code == 409
        assert (project.root / "work.txt").read_text() == "active"
    deleted = await clients.http.delete(f"/api/projects/{info.id}")
    assert deleted.status_code == 204
    assert not project.root.exists()
    async with async_session() as session:
        reloaded = await session.get(Thread, thread.id)
        assert reloaded is not None
        assert reloaded.status == "archived"
        assert reloaded.project_id is None
        assert await session.get(Volume, info.volume_id) is None
    assert (await clients.http.delete(f"/api/projects/{uuid7()}")).status_code == 404

    external_dir = tmp_path / "host-checkout"
    external_dir.mkdir()
    (external_dir / "keep.txt").write_text("external")
    external_volume = Volume(
        owner_id=clients.user.id,
        storage=clients.app.volumes.host_storage.get(external_dir),
    )
    external_project = Project(
        owner_id=clients.user.id,
        volume_id=external_volume.id,
        volume=Relation(external_volume),
        name="external-ref",
        enabled=False,
    )
    async with async_session() as session:
        session.add(external_project)
        await session.commit()
    assert (
        await clients.http.delete(f"/api/projects/{external_project.id}")
    ).status_code == 204
    assert (external_dir / "keep.txt").read_text() == "external"


async def test_mcp_creation_and_rest_update_use_arcanus_partial_schema(
    clients: Clients,
) -> None:
    created = await clients.mcp.call_tool(
        "projects_create", {"body": {"name": "new", "description": "original"}}
    )
    project = ProjectSummary.model_validate(created.structured_content)
    changed = await clients.http.patch(
        f"/api/projects/{project.id}", json={"name": "updated"}
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["description"] == "original"
    unchanged = await clients.mcp.call_tool(
        "projects_update", {"project_id": str(project.id), "body": {}}
    )
    assert unchanged.structured_content == ProjectSummary.model_validate(
        changed.json()
    ).model_dump(mode="json")


async def test_search_and_pagination_exclude_unavailable_projects(
    clients: Clients,
) -> None:
    for index in range(22):
        await clients.app.projects.create(clients.user.id, name=f"notes-{index:02}")
    other = await a_user("bob")
    await clients.app.projects.create(other.id, name="private")
    hidden = await clients.app.projects.create(clients.user.id, name="notes-hidden")
    await clients.http.patch(f"/api/projects/{hidden.id}", json={"enabled": False})
    for params in (
        {},
        {"limit": 1},
        {"query": "notes-21"},
        {"query": "private"},
        {"query": "notes-hidden"},
    ):
        response = await clients.http.get(
            "/api/projects", params={**params, "enabled": "true"}
        )
        result = await clients.mcp.call_tool("projects_list", params)
        assert response.status_code == 200
        assert result.structured_content == Page[ProjectSummary].model_validate(
            response.json()
        ).model_dump(mode="json")
    first = (await clients.http.get("/api/projects", params={"enabled": "true"})).json()
    assert len(first["items"]) == 20
    assert first["total"] == 22
    params = {"cursor": first["next_cursor"]}
    last = await clients.http.get("/api/projects", params={**params, "enabled": "true"})
    result = await clients.mcp.call_tool("projects_list", params)
    assert result.structured_content == Page[ProjectSummary].model_validate(
        last.json()
    ).model_dump(mode="json")
    assert len(last.json()["items"]) == 2
    assert not last.json()["has_more"]


@pytest.mark.parametrize("query", ["%", "_", "/"])
async def test_search_treats_wildcards_and_escape_characters_literally(
    clients: Clients, query: str
) -> None:
    await clients.app.projects.create(clients.user.id, name="unrelated")
    named = await clients.app.projects.create(
        clients.user.id, name=f"Contains {query} in its name"
    )
    described = await clients.app.projects.create(
        clients.user.id, name="described", description=f"Contains {query} here"
    )
    params: dict[str, str | int] = {"query": query, "limit": 1}
    for project in (named, described):
        response = await clients.http.get(
            "/api/projects", params={**params, "enabled": "true"}
        )
        assert response.status_code == 200
        page = Page[ProjectSummary].model_validate(response.json())
        assert [item.id for item in page] == [project.id]
        assert page.total == 2
        result = await clients.mcp.call_tool("projects_list", params)
        assert result.structured_content == page.model_dump(mode="json")
        if page.next_cursor is not None:
            params["cursor"] = page.next_cursor
    assert not page.has_more


@pytest.mark.parametrize(
    "params", [{"limit": 0}, {"limit": 101}, {"cursor": "invalid"}]
)
async def test_invalid_pagination_is_refused(
    clients: Clients, params: dict[str, JsonValue]
) -> None:
    response = await clients.http.get(
        "/api/projects", params={key: str(value) for key, value in params.items()}
    )
    assert response.status_code == 422
    with pytest.raises(ToolError):
        await clients.mcp.call_tool("projects_list", params)


@pytest.mark.parametrize(
    "body",
    [
        {"name": " "},
        {"name": None},
        {"enabled": None},
        {"owner_id": "ignored"},
        {"volume_id": "ignored"},
        {"root": "/tmp/no"},
    ],
)
async def test_update_validation_is_identical(
    clients: Clients, body: dict[str, JsonValue]
) -> None:
    project = await clients.app.projects.create(clients.user.id, name="keep")
    response = await clients.http.patch(f"/api/projects/{project.id}", json=body)
    assert response.status_code == 422, response.text
    with pytest.raises(ToolError):
        await clients.mcp.call_tool(
            "projects_update", {"project_id": str(project.id), "body": body}
        )
    stored = await clients.app.projects.get(clients.user.id, project_id=project.id)
    assert stored is not None
    assert stored.name == "keep"
    assert stored.enabled


@pytest.mark.parametrize("enabled", [False, True])
async def test_mcp_refuses_availability_controls(
    clients: Clients, enabled: bool
) -> None:
    project = await clients.app.projects.create(clients.user.id, name="keep")
    with pytest.raises(ToolError):
        await clients.mcp.call_tool(
            "projects_update",
            {"project_id": str(project.id), "body": {"enabled": enabled}},
        )
    with pytest.raises(ToolError):
        await clients.mcp.call_tool("projects_list", {"enabled": enabled})
    stored = await clients.app.projects.get(clients.user.id, project_id=project.id)
    assert stored is not None
    assert stored.enabled


async def test_owner_injection_and_duplicate_names_are_refused(
    clients: Clients,
) -> None:
    body = {"name": "injected", "owner_id": str(uuid7())}
    assert (await clients.http.post("/api/projects", json=body)).status_code == 422
    with pytest.raises(ToolError):
        await clients.mcp.call_tool("projects_create", {"body": body})
    first = await clients.app.projects.create(clients.user.id, name="first")
    await clients.app.projects.create(clients.user.id, name="taken")
    response = await clients.http.patch(
        f"/api/projects/{first.id}", json={"name": "taken"}
    )
    assert response.status_code == 409
    with pytest.raises(ToolError, match=response.json()["detail"]):
        await clients.mcp.call_tool(
            "projects_update", {"project_id": str(first.id), "body": {"name": "taken"}}
        )
    response = await clients.http.post("/api/projects", json={"name": "taken"})
    assert response.status_code == 422
    with pytest.raises(ToolError, match=response.json()["detail"]):
        await clients.mcp.call_tool("projects_create", {"body": {"name": "taken"}})


async def test_foreign_and_missing_ids_are_indistinguishable(clients: Clients) -> None:
    other = await a_user("bob")
    foreign = await clients.app.projects.create(other.id, name="private")
    for project_id in (foreign.id, uuid7()):
        assert (
            await clients.http.post(f"/api/projects/{project_id}/archive-threads")
        ).status_code == 404
        assert (
            await clients.http.get(f"/api/projects/{project_id}")
        ).status_code == 404
        assert (
            await clients.http.patch(
                f"/api/projects/{project_id}", json={"enabled": False}
            )
        ).status_code == 404
        for tool, arguments in (
            ("projects_get", {}),
            ("projects_update", {"body": {"name": "renamed"}}),
        ):
            with pytest.raises(ToolError, match="Project not found"):
                await clients.mcp.call_tool(
                    tool, {"project_id": str(project_id), **arguments}
                )
    assert foreign.root.is_dir()


@pytest.mark.parametrize("surface", ["rest", "mcp"])
async def test_promote_active_workspace_in_place(
    clients: Clients, surface: str
) -> None:
    thread = await clients.app.threads.ensure(
        ThreadKey(channel_tentacle_id="test", chat_type="thread", chat_id="work"),
        owner_id=clients.user.id,
    )
    clients.scope.thread_id = thread.id
    async with clients.app.workspaces.open(
        thread.id, None, clients.user.id
    ) as workspace:
        (workspace.path / "unfinished").write_text("keep")
        if surface == "rest":
            response = await clients.http.post(
                "/api/projects/promote",
                json={"volume_id": str(workspace.volume.id), "name": "kept"},
            )
            assert response.status_code == 201, response.text
            promoted = ProjectSummary.model_validate(response.json())
        else:
            result = await clients.mcp.call_tool(
                "projects_promote", {"body": {"name": "kept"}}
            )
            promoted = ProjectSummary.model_validate(result.structured_content)
        assert promoted.volume_id == workspace.volume.id
        fetched = await clients.mcp.call_tool(
            "projects_get", {"project_id": str(promoted.id)}
        )
        assert fetched.structured_content == ProjectSummary.model_validate(
            (await clients.http.get(f"/api/projects/{promoted.id}")).json()
        ).model_dump(mode="json")
    assert (workspace.path / "unfinished").read_text() == "keep"


async def test_promotion_refuses_foreign_missing_and_inactive_storage(
    clients: Clients,
) -> None:
    other = await a_user("bob")
    thread = await clients.app.threads.ensure(
        ThreadKey(channel_tentacle_id="test", chat_type="thread", chat_id="other"),
        owner_id=other.id,
    )
    async with clients.app.workspaces.open(thread.id, None, other.id) as workspace:
        for volume_id in (workspace.volume.id, uuid7()):
            response = await clients.http.post(
                "/api/projects/promote",
                json={"volume_id": str(volume_id), "name": "stolen"},
            )
            assert response.status_code == 404
            with pytest.raises(ToolError, match="Volume not found"):
                await clients.mcp.call_tool(
                    "projects_promote",
                    {"volume_id": str(volume_id), "body": {"name": "stolen"}},
                )
    with pytest.raises(ToolError, match="requires a current thread"):
        await clients.mcp.call_tool("projects_promote", {"body": {"name": "nothing"}})


async def test_authentication_and_browser_write_protection(clients: Clients) -> None:
    clients.http.headers.pop("X-Octomate-Request")
    response = await clients.http.post("/api/projects", json={"name": "no"})
    assert response.status_code == 403
    clients.http.cookies.clear()
    assert (await clients.http.get("/api/projects")).status_code == 401
    assert (
        await clients.http.post("/api/projects", json={"name": "no"})
    ).status_code == 401


async def test_catalog_moves_discovery_and_excludes_internal_fields(
    clients: Clients,
) -> None:
    instructions = project_instructions()
    assert "enabled" not in instructions
    assert "archiv" not in instructions
    tools = {tool.name: tool for tool in await clients.mcp.list_tools()}
    names = {name for name in tools if name.startswith("projects_")}
    assert names == {
        "projects_list",
        "projects_get",
        "projects_create",
        "projects_update",
        "projects_promote",
    }
    for name in names:
        schema = json.dumps(tools[name].input_schema)
        assert "owner_id" not in schema
        assert '"scope"' not in schema
        assert '"root"' not in schema
        assert '"enabled"' not in schema
        assert '"enabled"' not in json.dumps(tools[name].output_schema)
        assert "archiv" not in (tools[name].description or "").lower()
    with pytest.raises(ToolError):
        await clients.mcp.call_tool("gateway_inspect", {"reveal": "projects"})
    schema = clients.app.openapi()
    assert "/api/projects" in schema["paths"]
    update = schema["paths"]["/api/projects/{project_id}"]["patch"]
    assert "requestBody" in update


@pytest.mark.parametrize(
    "connected", ["api:read", "api:write", "api:read api:write"], indirect=True
)
async def test_project_routes_apply_oauth_permissions(
    connected: NativeConnection,
) -> None:
    client = connected.client
    assert connected.tokens.scope is not None
    scopes = connected.tokens.scope.split()
    listed = await client.get("/api/projects")
    assert listed.status_code == (200 if "api:read" in scopes else 403)
    created = await client.post("/api/projects", json={"name": "oauth"})
    assert created.status_code == (201 if "api:write" in scopes else 403)
    if created.status_code == 201:
        project_id = created.json()["id"]
        updated = await client.patch(
            f"/api/projects/{project_id}", json={"enabled": False}
        )
        assert updated.status_code == 200
        assert updated.json()["enabled"] is False


async def test_served_mcp_uses_the_bearer_owner_for_project_management(
    clients: Clients,
) -> None:
    await a_api_key(clients.user, "alice-projects", scopes=["mcp"])
    other = await a_user("bob")
    await a_api_key(other, "bob-projects", scopes=["mcp"])
    clients.app.connect(FakeAgent(id="claude", octomate=clients.app))
    async with (
        served(clients.app) as (_, app),
        over(
            clients.app, app, {**NATIVE, "Authorization": "Bearer alice-projects"}
        ) as alice,
        over(
            clients.app, app, {**NATIVE, "Authorization": "Bearer bob-projects"}
        ) as bob,
    ):
        result = await alice.call_tool("projects_create", {"body": {"name": "private"}})
        project = ProjectSummary.model_validate(result.structured_content)
        assert result.structured_content == ProjectSummary.model_validate(
            (await clients.http.get(f"/api/projects/{project.id}")).json()
        ).model_dump(mode="json")
        listing = await bob.call_tool("projects_list", {})
        assert not Page[ProjectSummary].model_validate(listing.structured_content).items
        with pytest.raises(ToolError, match="Project not found"):
            await bob.call_tool(
                "projects_update",
                {"project_id": str(project.id), "body": {"name": "renamed"}},
            )
