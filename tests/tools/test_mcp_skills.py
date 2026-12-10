from __future__ import annotations

import asyncio
import base64
import hashlib
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx2
import opendal
import pytest
from fastmcp import Client, Skill
from fastmcp.skills import SkillsClientExtension
from mcp.shared.exceptions import MCPError
from mcp.types import TextResourceContents
from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.config import OctomateConfig
from octomate.database import async_session
from octomate.managers.files import FileManager
from octomate.mcp.server import OCTOMATE_MCP_PATH
from octomate.schemas.skills import Skill as InstalledSkill
from octomate.schemas.user import User
from tests.support.agents import FakeAgent
from tests.support.skills import github_skill
from tests.support.users import a_api_key, a_user, auth_config
from tests.tools.test_mcp_serving import NATIVE, over, served


@pytest.fixture
def library() -> Skill:
    return Skill(
        name="handoff",
        description="Prepare a handoff for another agent.",
        instructions="Read references/checklist.md before handing off.\n",
        files={
            "references/checklist.md": "Include the current objective.\n",
            "scripts/check.py": 'print("handoff checked")\n',
            "assets/example.bin": b"\x00\x01\xff",
        },
    )


@pytest.fixture
async def owner(in_memory_engine: AsyncEngine) -> User:
    user = await a_user()
    await a_api_key(user, "skills-token", scopes=["mcp"])
    await a_api_key(user, "hooks-only", scopes=["hooks"])
    return user


@pytest.fixture
async def host(owner: User, library: Skill, tmp_path: Path) -> Octomate:
    host = Octomate(
        config=OctomateConfig(auth=auth_config()),
        files=FileManager(
            storage=opendal.AsyncOperator("fs", root=str(tmp_path / "contents"))
        ),
    )
    host.connect(FakeAgent(id="claude", octomate=host))
    await host.skills.install(owner.id, library)
    return host


async def test_remote_skill_discovery_and_verified_file_reads(
    host: Octomate, library: Skill, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = AsyncMock(wraps=host.files.read)
    monkeypatch.setattr(host.files, "read", read)
    async with (
        served(host) as (_, app),
        Client(
            over(
                host, app, {**NATIVE, "Authorization": "Bearer skills-token"}
            ).transport,
            extensions=[SkillsClientExtension()],
        ) as client,
    ):
        assert client.server_capabilities is not None
        assert client.server_capabilities.resources is not None
        assert "io.modelcontextprotocol/skills" in (
            client.server_capabilities.extensions or {}
        )
        [entry] = await client.list_skills()
        assert entry.frontmatter.name == "handoff"
        assert await client.get_skill(entry.uri) == entry
        assert isinstance(entry.resources, list)
        assert len(entry.resources) == 4
        prefix = entry.uri.removesuffix("SKILL.md")
        for resource in entry.resources:
            content = library.files[resource.uri.removeprefix(prefix)]
            assert resource.digest == f"sha256:{hashlib.sha256(content).hexdigest()}"
            assert resource.size == len(content)
        read.assert_not_awaited()
        downloaded = await client.read_skill(entry.uri)
        assert downloaded.files == library.files
        assert read.await_count == 4
        assert [
            tool.name for tool in await client.list_tools() if "skill" in tool.name
        ] == ["skill_install"]


async def test_legacy_clients_can_read_skills_as_ordinary_resources(
    host: Octomate,
) -> None:
    async with (
        served(host) as (_, app),
        over(
            host, app, {**NATIVE, "Authorization": "Bearer skills-token"}, mode="legacy"
        ) as client,
    ):
        resources = await client.list_resources()
        [resource] = [
            item
            for item in resources
            if str(item.uri).endswith("references/checklist.md")
        ]
        [content] = await client.read_resource(str(resource.uri))
        assert isinstance(content, TextResourceContents)
        assert content.text == "Include the current objective.\n"


async def test_catalog_tracks_installs_and_removed_records(
    host: Octomate, owner: User
) -> None:
    async with (
        served(host) as (_, app),
        Client(
            over(
                host, app, {**NATIVE, "Authorization": "Bearer skills-token"}
            ).transport,
            extensions=[SkillsClientExtension()],
            cache=False,
        ) as client,
    ):
        [original] = await client.list_skills()
        replacement = await host.skills.install(
            owner.id,
            Skill(
                name="handoff",
                description="New snapshot.",
                instructions="New instructions.",
            ),
        )
        entries = await client.list_skills()
        assert len(entries) == 2
        assert len({entry.uri for entry in entries}) == 2
        assert await client.get_skill(original.uri) == original
        # Removal policy is separate; discovery always reflects current records.
        async with async_session() as session:
            installed = await session.one(
                InstalledSkill,
                expressions=[
                    InstalledSkill["owner_id"] == owner.id,
                    InstalledSkill["id"] != replacement.id,
                ],
            )
            await session.delete(installed)
            await session.commit()
        assert len(await client.list_skills()) == 1
        with pytest.raises(MCPError):
            await client.get_skill(original.uri)
        with pytest.raises(MCPError):
            await client.read_resource(original.uri)


async def test_two_users_have_separate_catalogs_and_direct_reads(
    host: Octomate, library: Skill
) -> None:
    bob = await a_user("bob")
    await a_api_key(bob, "bob-token", scopes=["mcp"])
    async with (
        served(host) as (_, app),
        Client(
            over(
                host, app, {**NATIVE, "Authorization": "Bearer skills-token"}
            ).transport,
            extensions=[SkillsClientExtension()],
            cache=False,
        ) as alice_client,
        Client(
            over(host, app, {**NATIVE, "Authorization": "Bearer bob-token"}).transport,
            extensions=[SkillsClientExtension()],
            cache=False,
        ) as bob_client,
    ):
        [alice_entry] = await alice_client.list_skills()
        assert await bob_client.list_skills() == []
        assert await bob_client.list_resources() == []
        await host.skills.install(bob.id, library)
        [alice_entries, bob_entries] = await asyncio.gather(
            alice_client.list_skills(), bob_client.list_skills()
        )
        [bob_entry] = bob_entries
        assert alice_entries == [alice_entry]
        assert bob_entry.uri != alice_entry.uri
        assert (await bob_client.read_skill(bob_entry.uri)).files == library.files
        for client, foreign in ((alice_client, bob_entry), (bob_client, alice_entry)):
            with pytest.raises(MCPError):
                await client.get_skill(foreign.uri)
            for path in ("SKILL.md", "_manifest", "scripts/check.py"):
                with pytest.raises(MCPError):
                    await client.read_resource(
                        foreign.uri.removesuffix("SKILL.md") + path
                    )


@pytest.mark.parametrize("token", [None, "wrong", "hooks-only"])
@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("skills/list", {}),
        ("skills/get", {"uri": "skill://handoff/SKILL.md"}),
        ("resources/read", {"uri": "skill://handoff/scripts/check.py"}),
    ],
)
async def test_skill_discovery_and_reads_require_mcp_authorization(
    host: Octomate, token: str | None, method: str, params: dict[str, JsonValue]
) -> None:
    headers = {"Accept": "application/json, text/event-stream"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    async with (
        served(host) as (_, app),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://octomate"
        ) as client,
    ):
        response = await client.post(
            OCTOMATE_MCP_PATH,
            headers=headers,
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        )
    assert response.status_code in {401, 403}


async def test_skill_resources_cannot_escape_the_package(host: Octomate) -> None:
    async with (
        served(host) as (_, app),
        over(host, app, {**NATIVE, "Authorization": "Bearer skills-token"}) as client,
    ):
        [skill] = [
            item
            for item in await client.list_resources()
            if str(item.uri).endswith("SKILL.md")
        ]
        prefix = str(skill.uri).removesuffix("SKILL.md")
        for path in ("../../private.txt", "%2e%2e/%2e%2e/private.txt", "missing.txt"):
            with pytest.raises(MCPError):
                await client.read_resource(prefix + path)


@pytest.mark.parametrize("encoding", ["utf-8", "base64"])
async def test_agent_installs_prepared_files_for_its_authenticated_owner(
    host: Octomate,
    owner: User,
    encoding: str,
) -> None:
    skill = Skill(
        name="prepared",
        description="Agent prepared.",
        instructions="Use this skill.",
        files={"assets/binary.bin": b"\x00\xff"}
        if encoding == "base64"
        else {"references/check list.md": "Review.", "参考/步骤.md": "检查。"},
    )
    files = {
        path: base64.b64encode(data).decode() if encoding == "base64" else data.decode()
        for path, data in skill.files.items()
    }
    async with (
        served(host) as (_, app),
        Client(
            over(
                host, app, {**NATIVE, "Authorization": "Bearer skills-token"}
            ).transport,
            extensions=[SkillsClientExtension()],
            cache=False,
        ) as client,
    ):
        tool = next(
            tool for tool in await client.list_tools() if tool.name == "skill_install"
        )
        assert set(tool.input_schema["properties"]) == {"files", "encoding", "source"}
        result = await client.call_tool(
            "skill_install", {"files": files, "encoding": encoding}
        )
        assert not result.is_error
        entry = next(
            entry
            for entry in await client.list_skills()
            if entry.frontmatter.name == "prepared"
        )
        assert (await client.read_skill(entry.uri)).files == skill.files
    assert len(await host.skills.list(owner.id)) == 2
    other = await a_user("other")
    assert await host.skills.list(other.id) == []


@pytest.mark.parametrize(
    "path",
    [
        "",
        ".",
        "..",
        "../outside.txt",
        "/absolute.txt",
        "C:/absolute.txt",
        "C:relative.txt",
        "references\\check.md",
        "references//check.md",
        "references/./check.md",
        "references/../check.md",
        "references/",
        "references/\x00check.md",
    ],
)
async def test_install_rejects_unsafe_path_keys_before_calling_manager(
    host: Octomate,
    library: Skill,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    install = AsyncMock()
    monkeypatch.setattr(host.skills, "install_files", install)
    async with (
        served(host) as (_, app),
        Client(
            over(
                host, app, {**NATIVE, "Authorization": "Bearer skills-token"}
            ).transport
        ) as client,
    ):
        result = await client.call_tool(
            "skill_install",
            {"files": {"SKILL.md": library.files["SKILL.md"].decode(), path: "text"}},
            raise_on_error=False,
        )
        assert result.is_error
    install.assert_not_awaited()


@pytest.mark.parametrize("source", ["vercel", "github"])
async def test_source_installs_and_publishes_for_authenticated_owner(
    source: str,
    host: Octomate,
    owner: User,
    library: Skill,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github_skill(monkeypatch, library)
    async with (
        served(host) as (_, app),
        Client(
            over(
                host, app, {**NATIVE, "Authorization": "Bearer skills-token"}
            ).transport,
            extensions=[SkillsClientExtension()],
        ) as client,
    ):
        result = await client.call_tool(
            "skill_install",
            {
                "source": {
                    "source": "vercel",
                    "command": "npx skills add example/skills --skill handoff",
                }
            }
            if source == "vercel"
            else {
                "source": {
                    "source": "github",
                    "url": "https://github.com/example/skills/tree/main/skills/handoff",
                }
            },
        )
        assert not result.is_error
        entries = await client.list_skills()
        assert len(entries) == 2
        for entry in entries:
            assert (await client.read_skill(entry.uri)).files == library.files
    assert len(await host.skills.list(owner.id)) == 2
    other = await a_user("other")
    assert await host.skills.list(other.id) == []


@pytest.mark.parametrize(
    "source",
    [
        {},
        {"source": "unknown"},
        {"source": "vercel", "repository": "example/skills"},
        {
            "source": "vercel",
            "repository": "https://github.com/example/skills",
            "skill": "review",
        },
        {
            "source": "vercel",
            "repository": "example/skills;touch marker",
            "skill": "review",
        },
        {"source": "vercel", "repository": "example/skills", "skill": "*"},
        {
            "source": "vercel",
            "command": "npx skills add example/skills --skill review",
            "url": "https://github.com/example/skills",
        },
        {"source": "github", "url": "https://localhost/secret"},
        {"source": "github", "url": "https://user:token@github.com/example/skills"},
        {
            "source": "github",
            "url": "https://github.com/example/skills",
            "skill": "review",
        },
    ],
)
async def test_invalid_sources_fail_before_download(
    host: Octomate, monkeypatch: pytest.MonkeyPatch, source: dict[str, JsonValue]
) -> None:
    install = AsyncMock()
    monkeypatch.setattr(host.skills, "install_from_github", install)
    async with (
        served(host) as (_, app),
        Client(
            over(
                host, app, {**NATIVE, "Authorization": "Bearer skills-token"}
            ).transport
        ) as client,
    ):
        result = await client.call_tool(
            "skill_install", {"source": source}, raise_on_error=False
        )
        assert result.is_error
    install.assert_not_awaited()


@pytest.mark.parametrize("both", [False, True])
async def test_install_requires_exactly_one_input(
    host: Octomate, owner: User, library: Skill, both: bool
) -> None:
    async with (
        served(host) as (_, app),
        Client(
            over(
                host, app, {**NATIVE, "Authorization": "Bearer skills-token"}
            ).transport
        ) as client,
    ):
        result = await client.call_tool(
            "skill_install",
            {
                "source": {
                    "source": "vercel",
                    "command": "npx skills add example/skills --skill handoff",
                },
                "files": {"SKILL.md": library.files["SKILL.md"].decode()},
            }
            if both
            else {},
            raise_on_error=False,
        )
        assert result.is_error
        assert "exactly one" in str(result.content)
    assert len(await host.skills.list(owner.id)) == 1


async def test_vercel_download_failure_is_a_tool_error(
    host: Octomate, owner: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        host.skills,
        "install_from_github",
        AsyncMock(side_effect=ValueError("Sandboxed Git failed")),
    )
    async with (
        served(host) as (_, app),
        Client(
            over(
                host, app, {**NATIVE, "Authorization": "Bearer skills-token"}
            ).transport
        ) as client,
    ):
        result = await client.call_tool(
            "skill_install",
            {
                "source": {
                    "source": "vercel",
                    "command": "npx skills add example/skills --skill handoff",
                }
            },
            raise_on_error=False,
        )
        assert result.is_error
        assert "Sandboxed Git failed" in str(result.content)
    assert len(await host.skills.list(owner.id)) == 1


@pytest.mark.parametrize(
    "command",
    [
        "npx @aiforui/install --skill review",
        "npx skills add example/skills",
        "npx skills add example/skills --skill review extra",
        "npx skills add example/skills --skill review --skill other",
        "npx skills add example/skills --skill '*'",
        "npx skills add example/skills --skill",
        "npx skills add example/skills --skill review --global",
        "npx skills add example/skills --skill review --agent codex",
        "npx skills add example/skills --skill review; touch /tmp/marker",
        "npx skills add example/skills --skill '$(touch /tmp/marker)'",
        "npx skills add example/skills --skill 'review",
        "npx skills add https://gitlab.com/example/skills --skill review",
        "npx skills add https://localhost/skills --skill review",
        "npx skills add https://user:token@github.com/example/skills --skill review",
    ],
)
async def test_invalid_vercel_command_fails_before_network_access(
    host: Octomate, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    transport = Mock(side_effect=AssertionError("Unexpected network access"))
    monkeypatch.setattr("octomate.managers.skills.fetch_skill", transport)
    async with (
        served(host) as (_, app),
        Client(
            over(
                host, app, {**NATIVE, "Authorization": "Bearer skills-token"}
            ).transport
        ) as client,
    ):
        result = await client.call_tool(
            "skill_install",
            {"source": {"source": "vercel", "command": command}},
            raise_on_error=False,
        )
        assert result.is_error
    transport.assert_not_called()
