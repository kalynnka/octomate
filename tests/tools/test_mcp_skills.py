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
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import OctomateConfig
from octomate.database import async_session
from octomate.managers.gateway import GatewayManager
from octomate.mcp.gateway import CONVERSATION_HEADER
from octomate.mcp.server import OCTOMATE_MCP_PATH, octomate_mcp
from octomate.schemas.skills import PreparedSkillSource
from octomate.schemas.skills import Skill as InstalledSkill
from octomate.schemas.user import User
from tests.support.agents import FakeAgent
from tests.support.managers import fixed_session
from tests.support.skills import github_skill
from tests.support.users import a_api_key, a_user, auth_config
from tests.tools.test_mcp_serving import (
    DRIVEN_BEARER,
    NATIVE,
    a_driven_deployment,
    a_driven_turn,
    over,
    served,
)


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
    host = Octomate(config=OctomateConfig(auth=auth_config()))
    host.files.storage = opendal.AsyncOperator("fs", root=str(tmp_path / "contents"))
    host.connect(FakeAgent(id="claude", octomate=host))
    await host.skills.install_pack(
        owner.id, library.name, [library], source=PreparedSkillSource()
    )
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
        ] == ["skill_install", "skill_remove"]


async def test_native_skills_do_not_build_gateway_routes(
    host: Octomate, library: Skill, monkeypatch: pytest.MonkeyPatch
) -> None:
    routes = Mock(wraps=GatewayManager.available_routes)
    monkeypatch.setattr(GatewayManager, "available_routes", routes)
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
        [entry] = await client.list_skills()
        assert (await client.read_skill(entry.uri)).files == library.files
        routes.assert_not_called()
        result = await client.call_tool(
            "skill_install", {"files": {"SKILL.md": library.files["SKILL.md"].decode()}}
        )
        assert result.structured_content is not None
        [skill] = result.structured_content["skills"]
        await client.call_tool("skill_remove", {"skill_id": skill["id"]})
        routes.assert_not_called()


async def test_skill_owner_requires_a_live_turn_and_its_bearer(
    in_memory_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = await a_driven_deployment()
    turn = await a_driven_turn(host)
    listing = AsyncMock(wraps=host.skills.list)
    monkeypatch.setattr(host.skills, "list", listing)
    visitor = await a_user("visitor")
    await a_api_key(visitor, "visitor-token", scopes=["mcp"])
    headers = {CONVERSATION_HEADER: str(turn.conversation_id)}
    async with (
        served(host) as (_, app),
        Client(
            over(host, app, {**headers, **DRIVEN_BEARER}).transport,
            extensions=[SkillsClientExtension()],
            cache=False,
        ) as owner,
        Client(
            over(
                host, app, {**headers, "Authorization": "Bearer visitor-token"}
            ).transport,
            extensions=[SkillsClientExtension()],
            cache=False,
        ) as other,
    ):
        assert await owner.list_skills() == []
        listing.assert_awaited_with(turn.owner_id)
        listing.reset_mock()
        assert await other.list_skills() == []
        host.gateway.unregister(turn)
        assert await owner.list_skills() == []
        listing.assert_not_awaited()


async def test_in_process_skill_tool_uses_the_turn_owner_and_host_manager(
    in_memory_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = await a_driven_deployment()
    turn = await a_driven_turn(host)
    delete = AsyncMock()
    monkeypatch.setattr(host.skills, "delete", delete)
    server = octomate_mcp(
        fixed_session(turn),
        host.threads,
        host.nerves,
        artifacts=host.artifacts,
        conversations=host.conversations,
        files=host.files,
        manager=host.mcp,
        projects=host.projects,
        skills=host.skills,
        users=host.users,
        volumes=host.volumes,
    )
    skill_id = uuid7()
    async with Client(server) as client:
        await client.call_tool("skill_remove", {"skill_id": str(skill_id)})
    delete.assert_awaited_once_with(turn.owner_id, skill_id)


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


@pytest.mark.parametrize("pack_size", [1, 2])
async def test_catalog_tracks_pack_members_and_removed_records(
    host: Octomate, owner: User, pack_size: int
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
        replacement = await host.skills.install_pack(
            owner.id,
            "Handoff pack",
            [
                Skill(
                    name="handoff",
                    description="New snapshot.",
                    instructions="New instructions.",
                )
                for _ in range(pack_size)
            ],
            source=PreparedSkillSource(),
        )
        entries = await client.list_skills()
        assert len(entries) == pack_size + 1
        assert len({entry.uri for entry in entries}) == pack_size + 1
        for entry in entries:
            assert await client.get_skill(entry.uri)
        assert await client.get_skill(original.uri) == original
        # Removal policy is separate; discovery always reflects current records.
        async with async_session() as session:
            installed = await session.one(
                InstalledSkill,
                expressions=[
                    InstalledSkill["owner_id"] == owner.id,
                    InstalledSkill["pack_id"] != replacement.id,
                ],
            )
            await session.delete(installed)
            await session.commit()
        assert len(await client.list_skills()) == pack_size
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
        await host.skills.install_pack(
            bob.id, library.name, [library], source=PreparedSkillSource()
        )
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


@pytest.mark.parametrize("members", [1, 2])
async def test_remove_tool_deletes_only_the_selected_member_and_its_files(
    host: Octomate, owner: User, library: Skill, members: int
) -> None:
    pack = await host.skills.install_pack(
        owner.id, "Handoffs", [library] * members, source=PreparedSkillSource()
    )
    target = pack.skills[0]
    files = list(target.files.values())
    retained = {skill.id for skill in await host.skills.list(owner.id)} - {target.id}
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
            tool for tool in await client.list_tools() if tool.name == "skill_remove"
        )
        assert set(tool.input_schema["properties"]) == {"skill_id"}
        assert tool.annotations is not None
        assert tool.annotations.destructive_hint is True
        entry = next(
            entry for entry in await client.list_skills() if str(target.id) in entry.uri
        )
        result = await client.call_tool("skill_remove", {"skill_id": str(target.id)})
        assert not result.is_error
        assert "Skill removed." in str(result.content)
        assert entry.uri not in {skill.uri for skill in await client.list_skills()}
        with pytest.raises(MCPError):
            await client.get_skill(entry.uri)
        with pytest.raises(MCPError):
            await client.read_resource(entry.uri)
        repeated = await client.call_tool(
            "skill_remove", {"skill_id": str(target.id)}, raise_on_error=False
        )
        assert repeated.is_error
        assert "Skill unavailable" in str(repeated.content)
    assert {skill.id for skill in await host.skills.list(owner.id)} == retained
    assert (
        pack.id in {item.id for item in await host.skills.list_packs(owner.id)}
    ) == (members > 1)
    for stored in files:
        with pytest.raises(FileNotFoundError):
            await host.files.get(stored.id, owner_id=owner.id)
        assert await host.files.storage.exists(stored.key)
    for skill_id in retained:
        assert (
            await host.skills.read(owner.id, skill_id, "SKILL.md")
            == library.files["SKILL.md"]
        )
        await host.skills.delete(owner.id, skill_id)
    for stored in files:
        assert not await host.files.storage.exists(stored.key)


async def test_remove_tool_refuses_foreign_and_unknown_skills(
    host: Octomate, owner: User, library: Skill
) -> None:
    bob = await a_user("bob")
    [foreign] = (
        await host.skills.install_pack(
            bob.id, library.name, [library], source=PreparedSkillSource()
        )
    ).skills
    async with (
        served(host) as (_, app),
        Client(
            over(
                host, app, {**NATIVE, "Authorization": "Bearer skills-token"}
            ).transport
        ) as client,
    ):
        for skill_id in (foreign.id, uuid7(), foreign.pack_id):
            result = await client.call_tool(
                "skill_remove", {"skill_id": str(skill_id)}, raise_on_error=False
            )
            assert result.is_error
            assert "Skill unavailable" in str(result.content)
    assert len(await host.skills.list(owner.id)) == 1
    assert (
        await host.skills.read(bob.id, foreign.id, "SKILL.md")
        == library.files["SKILL.md"]
    )


async def test_remove_tool_validates_id_before_calling_manager(
    host: Octomate, monkeypatch: pytest.MonkeyPatch
) -> None:
    delete = AsyncMock()
    monkeypatch.setattr(host.skills, "delete", delete)
    async with (
        served(host) as (_, app),
        Client(
            over(
                host, app, {**NATIVE, "Authorization": "Bearer skills-token"}
            ).transport
        ) as client,
    ):
        result = await client.call_tool(
            "skill_remove", {"skill_id": "not-a-uuid"}, raise_on_error=False
        )
        assert result.is_error
    delete.assert_not_awaited()


@pytest.mark.parametrize("token", [None, "wrong", "hooks-only"])
@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("skills/list", {}),
        ("skills/get", {"uri": "skill://handoff/SKILL.md"}),
        ("resources/read", {"uri": "skill://handoff/scripts/check.py"}),
        (
            "tools/call",
            {"name": "skill_remove", "arguments": {"skill_id": str(uuid7())}},
        ),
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
        assert tool.output_schema is not None
        assert set(tool.output_schema["properties"]) == {
            "id",
            "name",
            "description",
            "source",
            "created_at",
            "skills",
        }
        result = await client.call_tool(
            "skill_install", {"files": files, "encoding": encoding}
        )
        assert not result.is_error
        pack = result.structured_content
        assert pack is not None
        assert set(pack) == {
            "id",
            "name",
            "description",
            "source",
            "created_at",
            "skills",
        }
        [installed] = pack["skills"]
        assert set(installed) == {"id", "pack_id", "manifest", "created_at"}
        assert installed["pack_id"] == pack["id"]
        assert installed["manifest"] == skill.manifest.model_dump(mode="json")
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
        pack = result.structured_content
        assert pack is not None
        [installed] = pack["skills"]
        assert installed["pack_id"] == pack["id"]
        assert installed["manifest"] == library.manifest.model_dump(mode="json")
        assert pack["source"]["source"] == source
        entries = await client.list_skills()
        assert len(entries) == 2
        for entry in entries:
            assert (await client.read_skill(entry.uri)).files == library.files
    assert len(await host.skills.list(owner.id)) == 2
    other = await a_user("other")
    assert await host.skills.list(other.id) == []


async def test_repository_command_publishes_all_members_through_mcp(
    host: Octomate, library: Skill, monkeypatch: pytest.MonkeyPatch
) -> None:
    second = Skill(name="ship", description="Ship code.", instructions="Ship.")
    github_skill(monkeypatch, library, other_skills={"skills/ship": second})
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
        result = await client.call_tool(
            "skill_install",
            {
                "source": {
                    "source": "vercel",
                    "command": "npx skills@latest add example/skills",
                }
            },
        )
        assert not result.is_error
        pack = result.structured_content
        assert pack is not None
        assert [member["manifest"] for member in pack["skills"]] == [
            library.manifest.model_dump(mode="json"),
            second.manifest.model_dump(mode="json"),
        ]
        assert len(await client.list_skills()) == 3
        entry = next(
            entry
            for entry in await client.list_skills()
            if entry.frontmatter.name == "ship"
        )
        assert (await client.read_skill(entry.uri)).files == second.files


async def test_install_tool_returns_every_member_of_the_installed_pack(
    host: Octomate,
    owner: User,
    library: Skill,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    second = Skill(name="ship", description="Ship code.", instructions="Ship.")
    installed = await host.skills.install_pack(
        owner.id, "Engineering", [library, second], source=PreparedSkillSource()
    )
    monkeypatch.setattr(host.skills, "install_files", AsyncMock(return_value=installed))
    async with (
        served(host) as (_, app),
        Client(
            over(
                host, app, {**NATIVE, "Authorization": "Bearer skills-token"}
            ).transport
        ) as client,
    ):
        result = await client.call_tool(
            "skill_install", {"files": {"SKILL.md": library.files["SKILL.md"].decode()}}
        )
        assert not result.is_error
        pack = result.structured_content
        assert pack is not None
        assert set(pack) == {
            "id",
            "name",
            "description",
            "source",
            "created_at",
            "skills",
        }
        assert pack["id"] == str(installed.id)
        assert [member["id"] for member in pack["skills"]] == [
            str(member.id) for member in installed.skills
        ]
        assert [member["manifest"] for member in pack["skills"]] == [
            library.manifest.model_dump(mode="json"),
            second.manifest.model_dump(mode="json"),
        ]
        for member in pack["skills"]:
            assert set(member) == {"id", "pack_id", "manifest", "created_at"}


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
    monkeypatch.setattr("octomate.managers.skills.SkillFetcher.fetch_skill", transport)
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
