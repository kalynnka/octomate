"""Explicit uploads through authenticated MCP calls and owner-only links."""

import base64
import json
from typing import Literal
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from arcanus import Page
from arcanus.materia.sqlalchemy import AsyncSession
from fastmcp import FastMCP
from mcp.shared.exceptions import MCPError
from pydantic import AnyHttpUrl, JsonValue
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import FileConfig
from octomate.database import async_session
from octomate.managers.files import CHUNK_SIZE, FileLimitExceeded
from octomate.mcp.artifacts import ArtifactResult, ArtifactUpload, artifact_upload
from octomate.mcp.gateway import CONVERSATION_HEADER
from octomate.mcp.server import octomate_mcp
from octomate.schemas.artifacts import (
    McpAppArtifact,
    McpAppArtifactMetadata,
    UploadedArtifactMetadata,
)
from octomate.schemas.files import File
from octomate.schemas.thread import ThreadArtifact
from octomate.schemas.user import User
from tentacles.claude.mcp import sdk_tool
from tests.agent.claude.test_mcp import a_turn, the_text
from tests.support.agents import FakeAgent
from tests.support.managers import fixed_session
from tests.support.users import a_api_key, a_user, an_owned_profile
from tests.tools.test_file_routes import browser as browser
from tests.tools.test_mcp_app_ledger import app_artifact as app_artifact
from tests.tools.test_mcp_app_ledger import app_entry as app_entry
from tests.tools.test_mcp_manager import connected
from tests.tools.test_mcp_serving import NATIVE, over, served


@pytest.fixture
async def host(browser: tuple[Octomate, User, httpx2.AsyncClient]) -> Octomate:
    host, owner, _ = browser
    host.config.artifacts.viewer_origin = AnyHttpUrl("http://octomate")
    host.config.artifacts.sandbox_origin = AnyHttpUrl("https://sandbox.example")
    host.config.artifacts.path = "/results"
    host.connect(FakeAgent(id="claude", octomate=host))
    await a_api_key(owner, "artifact-owner", scopes=["mcp"])
    await a_api_key(await a_user("other"), "artifact-other", scopes=["mcp"])
    await a_api_key(owner, "artifact-hooks", scopes=["hooks"])
    return host


@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"])
@pytest.mark.parametrize(
    ("filename", "data", "encoding", "media_type"),
    [
        ("report.txt", "报告 ✓".encode(), "utf-8", "text/plain"),
        ("data.bin", b"\x00\xff\x01", "base64", "application/octet-stream"),
        ("chart.png", b"\x89PNG\x00\xff", "base64", "image/png"),
        ("report.html", b"<h1>Report</h1>", "utf-8", "text/html"),
    ],
)
async def test_mcp_crud_and_owner_authenticated_content(
    host: Octomate,
    browser: tuple[Octomate, User, httpx2.AsyncClient],
    mode: Literal["legacy", "2026-07-28"],
    filename: str,
    data: bytes,
    encoding: str,
    media_type: str,
) -> None:
    _, owner, http = browser
    async with (
        served(host) as (_, app),
        over(
            host, app, {**NATIVE, "Authorization": "Bearer artifact-owner"}, mode=mode
        ) as client,
    ):
        created = ArtifactResult.model_validate(
            (
                await client.call_tool(
                    "artifact_create",
                    {
                        "title": "Report",
                        "file": {
                            "filename": filename,
                            "content": base64.b64encode(data).decode()
                            if encoding == "base64"
                            else data.decode(),
                            "encoding": encoding,
                        },
                    },
                )
            ).structured_content
        )
        artifact = created.artifact
        assert isinstance(artifact, UploadedArtifactMetadata)
        assert artifact.owner_id == owner.id
        assert (artifact.filename, artifact.media_type, artifact.size) == (
            filename,
            media_type,
            len(data),
        )
        assert "provider" not in artifact.model_dump()
        assert "key" not in artifact.model_dump()
        stored = await host.files.get(artifact.file_id, owner_id=owner.id)
        assert (stored.name, stored.media_type, stored.size) == (
            filename,
            media_type,
            len(data),
        )
        assert await host.files.read(stored.id, owner_id=owner.id) == data
        if artifact.kind == "file":
            assert (
                str(created.url)
                == f"http://octomate/api/files/{artifact.file_id}/content"
            )
            response = await http.get(str(created.url))
            assert response.status_code == 200
            assert response.content == data
            assert response.headers["content-type"].split(";")[0] == media_type
            assert response.headers["cache-control"] == "no-store"
            assert response.headers["x-content-type-options"] == "nosniff"
            assert response.headers["content-disposition"].startswith("attachment;")
        else:
            assert str(created.url) == f"http://octomate/results/{artifact.id}"
            response = await http.get(f"/api/artifacts/{artifact.id}")
            assert response.status_code == 200
            assert response.json()["html"] == data.decode()
        ids = {"artifact_id": str(artifact.id)}
        fetched = ArtifactResult.model_validate(
            (await client.call_tool("artifact_get", ids)).structured_content
        )
        assert fetched.model_dump() == created.model_dump()
        page = Page[ArtifactResult].model_validate(
            (await client.call_tool("artifact_list", {"limit": 1})).structured_content
        )
        assert [item.model_dump() for item in page.items] == [created.model_dump()]
        assert page.total == 1
        renamed = ArtifactResult.model_validate(
            (
                await client.call_tool("artifact_update", {**ids, "title": "Renamed"})
            ).structured_content
        )
        assert renamed.artifact.title == "Renamed"
        assert renamed.url == created.url
        replaced = ArtifactResult.model_validate(
            (
                await client.call_tool(
                    "artifact_update",
                    {
                        **ids,
                        "file": {"filename": filename, "content": "replacement"},
                    },
                )
            ).structured_content
        )
        assert isinstance(replaced.artifact, UploadedArtifactMetadata)
        assert replaced.artifact.id == artifact.id
        assert replaced.artifact.file_id != artifact.file_id
        assert replaced.artifact.size == len(b"replacement")
        with pytest.raises(FileNotFoundError):
            await host.files.get(artifact.file_id, owner_id=owner.id)
        if artifact.kind == "file":
            assert replaced.url != created.url
            assert (await http.get(str(created.url))).status_code == 404
            assert (await http.get(str(replaced.url))).content == b"replacement"
        else:
            assert replaced.url == created.url
        await client.call_tool("artifact_delete", ids)
        if artifact.kind == "file":
            assert (await http.get(str(replaced.url))).status_code == 404
        missing = await client.call_tool("artifact_get", ids, raise_on_error=False)
        assert missing.is_error
        assert (await host.artifacts.list(owner)).total == 0
        async with async_session() as session:
            assert await session.count(ThreadArtifact) == 0
            assert await session.count(File) == 0


async def test_owner_isolation_and_pagination(
    host: Octomate, browser: tuple[Octomate, User, httpx2.AsyncClient]
) -> None:
    _, _, http = browser
    async with (
        served(host) as (_, app),
        over(host, app, {**NATIVE, "Authorization": "Bearer artifact-owner"}) as owner,
        over(host, app, {**NATIVE, "Authorization": "Bearer artifact-other"}) as other,
    ):
        created = []
        for title in ["First", "Second"]:
            response = await owner.call_tool(
                "artifact_create",
                {"title": title, "file": {"filename": "file.txt", "content": title}},
            )
            created.append(ArtifactResult.model_validate(response.structured_content))
        first = Page[ArtifactResult].model_validate(
            (await owner.call_tool("artifact_list", {"limit": 1})).structured_content
        )
        second = Page[ArtifactResult].model_validate(
            (
                await owner.call_tool(
                    "artifact_list", {"cursor": first.next_cursor, "limit": 1}
                )
            ).structured_content
        )
        assert [item.model_dump() for item in first.items] == [created[0].model_dump()]
        assert first.has_more
        assert [item.model_dump() for item in second.items] == [created[1].model_dump()]
        assert not second.has_more
        foreign = Page[ArtifactResult].model_validate(
            (
                await other.call_tool("artifact_list", {"cursor": first.next_cursor})
            ).structured_content
        )
        assert foreign.total == 0
        for name in ["artifact_get", "artifact_update", "artifact_delete"]:
            response = await other.call_tool(
                name, {"artifact_id": str(created[0].artifact.id)}, raise_on_error=False
            )
            assert response.is_error
        foreign_upload = ArtifactResult.model_validate(
            (
                await other.call_tool(
                    "artifact_create",
                    {
                        "title": "Private",
                        "file": {"filename": "private.txt", "content": "secret"},
                    },
                )
            ).structured_content
        )
        assert (await http.get(str(foreign_upload.url))).status_code == 404
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=host)
        ) as anonymous:
            assert (await anonymous.get(str(created[0].url))).status_code == 401


@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"])
async def test_metadata_search_paginates_with_owner_scope(
    host: Octomate,
    mode: Literal["legacy", "2026-07-28"],
) -> None:
    async with (
        served(host) as (_, app),
        over(
            host, app, {**NATIVE, "Authorization": "Bearer artifact-owner"}, mode=mode
        ) as owner,
        over(
            host, app, {**NATIVE, "Authorization": "Bearer artifact-other"}, mode=mode
        ) as other,
    ):
        created = []
        for title in ["Report first", "Unrelated", "Report second"]:
            response = await owner.call_tool(
                "artifact_create",
                {
                    "title": title,
                    "file": {"filename": "data.txt", "content": "body-only"},
                },
            )
            created.append(ArtifactResult.model_validate(response.structured_content))
        first = Page[ArtifactResult].model_validate(
            (
                await owner.call_tool(
                    "artifact_search", {"query": "REPORT", "limit": 1}
                )
            ).structured_content
        )
        assert first.total == 2
        assert first.has_more
        assert [item.artifact.id for item in first.items] == [created[0].artifact.id]
        second = Page[ArtifactResult].model_validate(
            (
                await owner.call_tool(
                    "artifact_search",
                    {"query": "REPORT", "limit": 1, "cursor": first.next_cursor},
                )
            ).structured_content
        )
        assert second.total == 2
        assert not second.has_more
        assert [item.artifact.id for item in second.items] == [created[2].artifact.id]
        assert second.items[0].url == created[2].url
        foreign = Page[ArtifactResult].model_validate(
            (
                await other.call_tool(
                    "artifact_search", {"query": "REPORT", "cursor": first.next_cursor}
                )
            ).structured_content
        )
        assert foreign.total == 0
        assert not foreign.items
        contents = Page[ArtifactResult].model_validate(
            (
                await owner.call_tool("artifact_search", {"query": "body-only"})
            ).structured_content
        )
        assert contents.total == 0
        invalid = await owner.call_tool(
            "artifact_search", {"query": " "}, raise_on_error=False
        )
        assert invalid.is_error


@pytest.mark.parametrize(
    "file",
    [
        {"filename": "data.bin", "content": "not base64!", "encoding": "base64"},
        {"filename": "../secret.txt", "content": "text"},
        {"filename": "report\nfinal.txt", "content": "text"},
        {"filename": "file.txt", "content": "text", "encoding": "hex"},
        {"filename": "empty.html", "content": ""},
        {"filename": "invalid.html", "content": "/w==", "encoding": "base64"},
    ],
)
async def test_invalid_uploads_do_not_persist(
    host: Octomate,
    browser: tuple[Octomate, User, httpx2.AsyncClient],
    file: dict[str, JsonValue],
) -> None:
    _, owner, _ = browser
    async with (
        served(host) as (_, app),
        over(host, app, {**NATIVE, "Authorization": "Bearer artifact-owner"}) as client,
    ):
        response = await client.call_tool(
            "artifact_create", {"title": "Invalid", "file": file}, raise_on_error=False
        )
        assert response.is_error
    assert (await host.artifacts.list(owner)).total == 0
    async with async_session() as session:
        assert await session.count(File) == 0


@pytest.mark.parametrize("content", ["MTIzNDU=", "MTIzNDU2Nw=="])
def test_oversized_base64_is_refused_before_decoding(content: str) -> None:
    limits = FileConfig.model_validate({"max_file_size": 4, "max_message_size": 8})
    file = ArtifactUpload(filename="data.bin", encoding="base64", content=content)
    with (
        patch("octomate.mcp.artifacts.base64.b64decode") as decode,
        pytest.raises(FileLimitExceeded),
        artifact_upload(file, limits),
    ):
        pytest.fail("unexpected upload")
    decode.assert_not_called()


def test_utf8_upload_counts_bytes_across_chunks() -> None:
    limits = FileConfig.model_validate({"max_file_size": CHUNK_SIZE + 3})
    file = ArtifactUpload(filename="data.txt", content="a" * CHUNK_SIZE + "✓")
    with artifact_upload(file, limits) as upload:
        assert upload.file.read() == file["content"].encode()
    file["content"] += "!"
    with pytest.raises(FileLimitExceeded), artifact_upload(file, limits):
        pytest.fail("unexpected upload")


@pytest.mark.parametrize(
    ("browser", "encoding", "accepted", "oversized"),
    [
        ({"max_file_size": 4, "max_message_size": 1}, "utf-8", "✓a", "✓ab"),
        ({"max_file_size": 4, "max_message_size": 8}, "base64", "MTIzNA==", "MTIzNDU="),
        ({"max_file_size": 5, "max_message_size": 4}, "base64", "MTIz", "MTIzNA=="),
    ],
    indirect=["browser"],
)
async def test_mcp_upload_limits_preserve_existing_artifacts(
    host: Octomate,
    browser: tuple[Octomate, User, httpx2.AsyncClient],
    encoding: str,
    accepted: str,
    oversized: str,
) -> None:
    _, owner, _ = browser
    file = {"filename": "data.bin", "encoding": encoding}
    rejected = {"title": "Rejected", "file": {**file, "content": oversized}}
    async with (
        served(host) as (_, app),
        over(host, app, {**NATIVE, "Authorization": "Bearer artifact-owner"}) as client,
    ):
        created = await client.call_tool(
            "artifact_create",
            {"title": "Original", "file": {**file, "content": accepted}},
        )
        original = ArtifactResult.model_validate(created.structured_content).artifact
        assert isinstance(original, UploadedArtifactMetadata)
        for tool, args in [
            ("artifact_create", rejected),
            ("artifact_update", {**rejected, "artifact_id": str(original.id)}),
        ]:
            result = await client.call_tool(tool, args, raise_on_error=False)
            assert result.is_error
            assert result.structured_content is None

    assert (await host.artifacts.list(owner)).total == 1
    assert (await host.artifacts.get(original.id, owner)).title == "Original"
    expected = base64.b64decode(accepted) if encoding == "base64" else accepted.encode()
    assert await host.files.read(original.file_id, owner_id=owner.id) == expected
    async with async_session() as session:
        assert await session.count(File) == 1


async def test_content_type_precedence_and_html_replacement_validation(
    host: Octomate, browser: tuple[Octomate, User, httpx2.AsyncClient]
) -> None:
    _, owner, _ = browser
    async with (
        served(host) as (_, app),
        over(host, app, {**NATIVE, "Authorization": "Bearer artifact-owner"}) as client,
    ):
        plain = ArtifactResult.model_validate(
            (
                await client.call_tool(
                    "artifact_create",
                    {
                        "title": "Text",
                        "file": {
                            "filename": "file.html",
                            "content": "text",
                            "content_type": "text/plain",
                        },
                    },
                )
            ).structured_content
        )
        assert plain.artifact.kind == "file"
        html = ArtifactResult.model_validate(
            (
                await client.call_tool(
                    "artifact_create",
                    {
                        "title": "HTML",
                        "file": {"filename": "file.html", "content": "<h1>HTML</h1>"},
                    },
                )
            ).structured_content
        )
        assert html.artifact.kind == "html"
        rejected = await client.call_tool(
            "artifact_update",
            {
                "artifact_id": str(html.artifact.id),
                "title": "Invalid",
                "file": {"filename": "file.txt", "content": "text"},
            },
            raise_on_error=False,
        )
        assert rejected.is_error
    assert (await host.artifacts.get(html.artifact.id, owner)).title == "HTML"


@pytest.mark.parametrize("token", [None, "wrong", "artifact-hooks"])
async def test_tools_require_mcp_authorization(
    host: Octomate, token: str | None
) -> None:
    headers = {**NATIVE, **({"Authorization": f"Bearer {token}"} if token else {})}
    async with served(host) as (_, app):
        with pytest.raises(MCPError):
            async with over(host, app, headers) as client:
                await client.call_tool("artifact_list", {})


@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"])
async def test_mcp_app_metadata_and_ledger_refusal(
    host: Octomate,
    app_artifact: McpAppArtifact,
    app_entry: ThreadArtifact,
    mode: Literal["legacy", "2026-07-28"],
) -> None:
    async with async_session() as session:
        session.add(app_artifact)
        await session.commit()
        owner = await session.get(User, app_artifact.owner_id)
    assert owner is not None
    await a_api_key(owner, "artifact-app", scopes=["mcp"])
    ids = {"artifact_id": str(app_artifact.id)}
    async with (
        connected(host.mcp, FastMCP("artifact source")),
        served(host) as (_, app),
        over(
            host, app, {**NATIVE, "Authorization": "Bearer artifact-app"}, mode=mode
        ) as client,
    ):
        saved = ArtifactResult.model_validate(
            (await client.call_tool("artifact_get", ids)).structured_content
        )
        assert isinstance(saved.artifact, McpAppArtifactMetadata)
        assert str(saved.url) == f"http://octomate/results/{app_artifact.id}"
        await client.call_tool("artifact_update", {**ids, "title": "Renamed"})
        for name, arguments in (
            ("artifact_get", ids),
            ("artifact_list", {}),
            ("artifact_search", {"query": "Renamed"}),
            ("artifact_update", {**ids, "title": "Renamed"}),
        ):
            response = await client.call_tool(name, arguments)
            payload = json.dumps(response.structured_content)
            assert '"kind": "mcp_app"' in payload
            assert "invocation" not in payload
            assert "source" not in payload
            assert "uiOnly" not in payload
            assert "complete output" not in payload
            assert "<diagram>" not in payload
        refused = await client.call_tool(
            "artifact_update",
            {**ids, "file": {"filename": "app.html", "content": "replacement"}},
            raise_on_error=False,
        )
        assert refused.is_error
        async with async_session() as session:
            session.add(app_entry)
            await session.commit()
        referenced = await client.call_tool(
            "artifact_delete", ids, raise_on_error=False
        )
        assert referenced.is_error
    assert (await host.artifacts.get(app_artifact.id, owner)).title == "Renamed"


async def test_missing_origin_and_commit_failure_return_no_link(
    host: Octomate,
    browser: tuple[Octomate, User, httpx2.AsyncClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, owner, _ = browser
    arguments = {"title": "Report", "file": {"filename": "file.txt", "content": "text"}}
    async with (
        served(host) as (_, app),
        over(host, app, {**NATIVE, "Authorization": "Bearer artifact-owner"}) as client,
    ):
        host.config.artifacts.viewer_origin = None
        missing = await client.call_tool(
            "artifact_create", arguments, raise_on_error=False
        )
        assert missing.is_error
        assert missing.structured_content is None
        host.config.artifacts.viewer_origin = AnyHttpUrl("http://octomate")
        with monkeypatch.context() as patch:
            patch.setattr(
                AsyncSession,
                "commit",
                AsyncMock(side_effect=RuntimeError("commit failed")),
            )
            failed = await client.call_tool(
                "artifact_create", arguments, raise_on_error=False
            )
        assert failed.is_error
        assert failed.structured_content is None
    assert (await host.artifacts.list(owner)).total == 0


async def test_claude_adapter_upload_and_missing_artifact_error(
    host: Octomate, browser: tuple[Octomate, User, httpx2.AsyncClient]
) -> None:
    _, owner, _ = browser
    scope = a_turn(user_profile=an_owned_profile(user=owner))
    server = octomate_mcp(
        fixed_session(scope),
        host.threads,
        scope.nerves,
        artifacts=host.artifacts,
        conversations=host.conversations,
        files=host.files,
        manager=host.mcp,
        projects=host.projects,
        skills=host.skills,
        users=host.users,
        volumes=host.volumes,
    )
    create = await server.get_tool("artifact_create")
    get = await server.get_tool("artifact_get")
    assert create is not None
    assert get is not None
    uploaded = await sdk_tool(create, server).handler(
        {"title": "Claude", "file": {"filename": "claude.txt", "content": "hello"}}
    )
    saved = ArtifactResult.model_validate_json(the_text(uploaded))
    assert saved.artifact.owner_id == owner.id
    missing = await sdk_tool(get, server).handler({"artifact_id": str(uuid7())})
    assert missing["is_error"] is True
    assert "Artifact unavailable" in the_text(missing)


async def test_driven_session_uses_its_verified_owner(
    host: Octomate, browser: tuple[Octomate, User, httpx2.AsyncClient]
) -> None:
    _, owner, _ = browser
    scope = a_turn(user_profile=an_owned_profile(user=owner))
    scope.conversation_id = uuid7()
    host.gateway.register(scope)
    async with (
        served(host) as (_, app),
        over(
            host,
            app,
            {
                "Authorization": "Bearer artifact-owner",
                CONVERSATION_HEADER: str(scope.conversation_id),
            },
        ) as client,
    ):
        created = ArtifactResult.model_validate(
            (
                await client.call_tool(
                    "artifact_create",
                    {
                        "title": "Driven",
                        "file": {"filename": "driven.txt", "content": "hello"},
                    },
                )
            ).structured_content
        )
        assert created.artifact.owner_id == owner.id
        tools = {tool.name: tool for tool in await client.list_tools()}
        assert tools["artifact_create"].input_schema["required"] == ["title", "file"]
        assert set(tools["artifact_create"].input_schema["properties"]) == {
            "title",
            "file",
        }
    host.gateway.unregister(scope)
