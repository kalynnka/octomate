"""GitHub project connection choices stay within the authenticated owner's MCPs."""

from collections.abc import AsyncGenerator
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.database import async_session
from octomate.managers.project import ProjectManager
from octomate.managers.storages import HostStorageManager
from octomate.managers.volumes import VolumeManager
from octomate.schemas.mcp import BearerMcp, NoAuthMcp, OAuthMcp
from octomate.schemas.oauth import OAuthConnection
from octomate.schemas.project import GithubProject
from octomate.schemas.user import User
from octomate.tentacles.github import GithubTentacle
from octomate.tentacles.github.ink import GithubConnectionRequired, GithubInk
from tests.support.managers import a_project, a_registry
from tests.support.users import a_user


@pytest.fixture
def projects(in_memory_engine: AsyncEngine, tmp_path: Path) -> ProjectManager:
    return ProjectManager(
        volumes=VolumeManager(host_storage=HostStorageManager(tmp_path))
    )


@pytest.fixture
async def github(in_memory_engine: AsyncEngine) -> AsyncGenerator[GithubInk]:
    host = Octomate()
    tentacle = host.tentacles["github-projects"]
    assert isinstance(tentacle, GithubTentacle)
    async with tentacle:
        yield tentacle.ink


async def connection(
    owner: User, namespace: str = "github", *, enabled: bool = True
) -> BearerMcp:
    instance = BearerMcp(
        user_id=owner.id,
        name=namespace,
        namespace=namespace,
        url="https://api.githubcopilot.com/mcp/",
        encrypted_token=b"sealed-test-credential",
        enabled=enabled,
    )
    async with async_session() as session:
        session.add(instance)
        await session.commit()
    return instance


async def test_sole_connection_can_be_selected_without_an_id(
    github: GithubInk,
) -> None:
    owner = await a_user()
    installed = await connection(owner)
    assert (await github.select_connection(owner.id)).id == installed.id


async def test_multiple_connections_require_an_explicit_choice(
    github: GithubInk,
) -> None:
    owner = await a_user()
    personal = await connection(owner, "personal")
    work = await connection(owner, "work")
    with pytest.raises(GithubConnectionRequired) as error:
        await github.select_connection(owner.id)
    assert [item.id for item in error.value.connections] == [personal.id, work.id]
    assert [item.name for item in error.value.connections] == ["personal", "work"]
    assert "sealed-test-credential" not in str(error.value.connections)
    assert (await github.select_connection(owner.id, work.id)).id == work.id


async def test_foreign_and_missing_connections_are_indistinguishable(
    github: GithubInk,
) -> None:
    owner = await a_user()
    foreign = await connection(await a_user("other"))
    assert await github.connections(owner.id) == []
    for mcp_id in (foreign.id, uuid7()):
        with pytest.raises(FileNotFoundError, match="GitHub connection not found"):
            await github.select_connection(owner.id, mcp_id)


async def test_disabled_connection_is_not_replaced_by_another(
    github: GithubInk,
) -> None:
    owner = await a_user()
    disabled = await connection(owner, "disabled", enabled=False)
    await connection(owner, "active")
    with pytest.raises(FileNotFoundError, match="GitHub connection not found"):
        await github.select_connection(owner.id, disabled.id)


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/mcp/",
        "https://api.githubcopilot.com.evil.example/mcp/",
        "http://api.githubcopilot.com/mcp/",
        "https://api.githubcopilot.com:8443/mcp/",
        "https://user@api.githubcopilot.com/mcp/",
        "https://api.githubcopilot.com/mcp-impersonator/",
        "https://api.githubcopilot.com/mcp/?token=secret",
        "https://api.githubcopilot.com/mcp/#fragment",
    ],
)
async def test_arbitrary_mcp_credentials_are_not_github_connections(
    github: GithubInk, url: str
) -> None:
    owner = await a_user()
    instance = BearerMcp(
        user_id=owner.id,
        name="github",
        namespace="github",
        url=url,
        encrypted_token=b"sealed-test-credential",
    )
    async with async_session() as session:
        session.add(instance)
        await session.commit()
    with pytest.raises(ValueError, match="Connect a GitHub MCP"):
        await github.select_connection(owner.id)


@pytest.mark.parametrize(
    "url",
    [
        "https://api.githubcopilot.com/mcp",
        "https://api.githubcopilot.com/mcp/readonly",
        "https://api.githubcopilot.com/mcp/x/issues/readonly",
    ],
)
async def test_official_endpoint_variants_are_eligible(
    github: GithubInk, url: str
) -> None:
    owner = await a_user()
    instance = BearerMcp(
        user_id=owner.id,
        name="GitHub",
        namespace="github",
        url=url,
        encrypted_token=b"sealed-test-credential",
    )
    async with async_session() as session:
        session.add(instance)
        await session.commit()
    assert (await github.select_connection(owner.id)).id == instance.id


async def test_oauth_choices_require_an_active_owner_grant(
    github: GithubInk,
) -> None:
    owner = await a_user()
    instance = OAuthMcp(
        user_id=owner.id,
        name="GitHub",
        namespace="github",
        url="https://api.githubcopilot.com/mcp/",
    )
    unauthenticated = NoAuthMcp(
        user_id=owner.id,
        name="Public",
        namespace="public",
        url=instance.url,
    )
    async with async_session() as session:
        session.add_all([instance, unauthenticated])
        await session.commit()
    assert await github.connections(owner.id) == []
    grant = OAuthConnection(
        user_id=owner.id,
        mcp_id=instance.id,
        connector_id="mcp",
        encrypted_tokens=b"sealed-test-grant",
    )
    async with async_session() as session:
        session.add(grant)
        await session.commit()
    assert (await github.select_connection(owner.id)).id == instance.id
    async with async_session() as session:
        stored = await session.get(OAuthConnection, grant.id)
        assert stored is not None
        stored.status = "invalid"
        await session.commit()
    assert await github.connections(owner.id) == []


async def test_installation_removal_disconnects_but_keeps_the_project(
    projects: ProjectManager, tmp_path: Path
) -> None:
    owner = await a_user()
    instance = await connection(owner)
    project = a_project(
        tmp_path / "repository",
        owner_id=owner.id,
        remote_url="https://github.com/example/repository.git",
    )
    assert isinstance(project, GithubProject)
    project.mcp_id = instance.id
    project.root.mkdir()
    (project.root / "keep.txt").write_text("retained")
    await a_registry(project)
    stored = await projects.get(owner.id, project_id=project.id)
    assert isinstance(stored, GithubProject)
    assert stored.mcp_id == instance.id
    async with async_session() as session:
        installation = await session.get(BearerMcp, instance.id)
        assert installation is not None
        await session.delete(installation)
        await session.commit()
    stored = await projects.get(owner.id, project_id=project.id)
    assert isinstance(stored, GithubProject)
    assert stored.mcp_id is None
    assert (stored.root / "keep.txt").read_text() == "retained"
    assert (await stored.volume).id == project.volume_id
