"""Real Git reads through the owner-bound transport with a local GitHub stand-in."""

import asyncio
import os
import ssl
from base64 import b64encode
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path
from typing import Literal
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate.config.mirrors import GitIdentity
from octomate.database import async_session
from octomate.managers.oauth import OAuthManager
from octomate.managers.project import ProjectManager
from octomate.managers.storages import HostStorageManager
from octomate.managers.user import UserManager
from octomate.managers.volumes import VolumeManager
from octomate.managers.workspaces.mirrors import MirrorManager
from octomate.schemas.mcp import BearerMcp, OAuthMcp
from octomate.schemas.oauth import OAuthConnection, OAuthTokenPayload
from octomate.schemas.project import GithubProject, Project
from octomate.schemas.user import User
from octomate.schemas.volumes import Volume
from octomate.schemas.volumes.git import GitCommandError, run_git
from octomate.tentacles.github import GithubTentacle
from octomate.tentacles.github.ink import GithubConnectionRequired, GithubInk
from tests.support.managers import a_project
from tests.support.users import a_user

TOKEN = "github-owner-token-test-only"
REMOTE = "https://github.com/example/repository.git"


class GithubServer:
    def __init__(self, path: Path) -> None:
        self.path: Path = path
        self.requests: list[web.Request] = []
        self.url: str = ""
        self.status: int = 200
        self.started: asyncio.Event = asyncio.Event()
        self.release: asyncio.Event = asyncio.Event()
        self.release.set()

    async def respond(self, request: web.Request) -> web.Response:
        self.requests.append(request)
        self.started.set()
        await self.release.wait()
        assert request.url.path.startswith("/example/repository.git/")
        expected = b64encode(f"x-access-token:{TOKEN}".encode()).decode()
        assert request.headers["authorization"] == f"Basic {expected}"
        if self.status != 200:
            return web.Response(
                status=self.status,
                headers={"Location": "https://other.example/private"},
                text=f"Never forward this body: {TOKEN}",
            )
        content = await request.read()
        environment = {
            **os.environ,
            "GIT_PROJECT_ROOT": str(self.path.parent),
            "GIT_HTTP_EXPORT_ALL": "1",
            "PATH_INFO": request.url.path.removeprefix("/example"),
            "REQUEST_METHOD": request.method,
            "QUERY_STRING": request.query_string,
            "CONTENT_TYPE": request.headers.get("content-type", ""),
            "CONTENT_LENGTH": str(len(content)),
        }
        process = await asyncio.create_subprocess_exec(
            "git",
            "http-backend",
            env=environment,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate(content)
        assert process.returncode == 0, stderr.decode()
        header, body = stdout.split(b"\r\n\r\n", 1)
        headers = dict(line.decode().split(": ", 1) for line in header.split(b"\r\n"))
        status = int(headers.pop("Status", "200 OK").split()[0])
        return web.Response(status=status, headers=headers, body=body)


@pytest.fixture
async def upstream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[GithubServer]:
    path = tmp_path / "upstream" / "repository.git"
    await run_git("init", "--template=", "-b", "main", str(path), isolated=True)
    (path / "readme.md").write_text("initial")
    await run_git("add", "readme.md", cwd=path, isolated=True)
    await run_git(
        *GitIdentity().commit_flags, "commit", "-m", "initial", cwd=path, isolated=True
    )
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    upstream = GithubServer(path)
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", upstream.respond)
    server = TestServer(app)
    await server.start_server(ssl=context)
    upstream.url = str(server.make_url("/example/repository.git"))
    original_url = GithubProject.https_url

    def local_url(project: GithubProject) -> str:
        return original_url.__get__(project).replace(REMOTE, upstream.url)

    async def local_git(
        *args: str,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        isolated: bool = False,
    ) -> str:
        return await run_git(
            *args,
            cwd=cwd,
            isolated=isolated,
            env={**(env or {}), "GIT_SSL_CAINFO": str(cert_path)},
        )

    monkeypatch.setattr(GithubProject, "https_url", property(local_url))
    monkeypatch.setattr("octomate.tentacles.github.ink.run_git", local_git)
    try:
        yield upstream
    finally:
        await server.close()


@pytest.fixture
def oauth() -> OAuthManager:
    return OAuthManager(
        users=UserManager(),
        authorization_lifetime=timedelta(minutes=10),
        token_refresh_leeway=timedelta(seconds=30),
        encryption_key=SecretStr(b64encode(b"t" * 32).decode()),
    )


@pytest.fixture
async def owner(in_memory_engine: AsyncEngine) -> User:
    return await a_user()


@pytest.fixture
async def connection(owner: User, oauth: OAuthManager) -> BearerMcp:
    mcp_id = uuid7()
    assert oauth.cipher is not None
    installation = BearerMcp(
        id=mcp_id,
        user_id=owner.id,
        name="Personal",
        namespace="personal/github",
        url="https://api.githubcopilot.com/mcp/",
        encrypted_token=oauth.cipher.encrypt(TOKEN, context=f"mcp:{owner.id}:{mcp_id}"),
    )
    async with async_session() as session:
        session.add(installation)
        await session.commit()
    return installation


@pytest.fixture
def projects(
    oauth: OAuthManager, upstream: GithubServer, tmp_path: Path
) -> ProjectManager:
    return ProjectManager(
        volumes=VolumeManager(host_storage=HostStorageManager(tmp_path / "storage")),
        github=GithubInk(oauth, endpoint=GithubTentacle.upstream),
    )


async def test_create_github_repository_and_persist_only_the_selected_connection(
    projects: ProjectManager,
    owner: User,
    connection: BearerMcp,
    upstream: GithubServer,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawn = AsyncMock(wraps=asyncio.create_subprocess_exec)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    created = await projects.create(
        owner.id, name="repo", remote_url=REMOTE, mcp_id=connection.id
    )
    stored = await projects.get(owner.id, project_id=created.id)
    assert isinstance(stored, GithubProject)
    assert stored.mcp_id == connection.id
    assert (stored.root / "readme.md").read_text() == "initial"
    assert (
        await run_git("remote", "get-url", "origin", cwd=stored.root)
        == upstream.url + "\n"
    )
    assert await run_git("rev-parse", "HEAD", cwd=stored.root) == await run_git(
        "rev-parse", "HEAD", cwd=upstream.path
    )
    assert TOKEN not in stored.model_dump_json()
    assert TOKEN not in caplog.text
    encoded = b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    for call in spawn.call_args_list:
        assert TOKEN not in repr(call.args)
        assert encoded not in repr(call.args)
        environment = call.kwargs["env"]
        if "clone" in call.args:
            assert environment["OCTOMATE_GITHUB_AUTHORIZATION"] == (
                f"Authorization: Basic {encoded}"
            )
        else:
            assert "OCTOMATE_GITHUB_AUTHORIZATION" not in environment
    assert "OCTOMATE_GITHUB_AUTHORIZATION" not in os.environ
    assert encoded not in (stored.root / ".git/config").read_text()
    assert TOKEN not in (stored.root / ".git/config").read_text()
    assert (await stored.volume).owner_id == owner.id


async def test_mirror_clone_and_fetch_use_the_same_connection(
    projects: ProjectManager,
    owner: User,
    connection: BearerMcp,
    upstream: GithubServer,
) -> None:
    project = await projects.create(owner.id, name="repo", remote_url=REMOTE)
    mirrors = MirrorManager(volumes=projects.volumes, github=projects.github)
    mirror = await mirrors.sync(project)
    (upstream.path / "new.md").write_text("next")
    await run_git("add", "new.md", cwd=upstream.path, isolated=True)
    await run_git(
        *GitIdentity().commit_flags,
        "commit",
        "-m",
        "next",
        cwd=upstream.path,
        isolated=True,
    )
    await mirrors.sync(project)
    assert (mirror.path / "new.md").read_text() == "next"
    assert (
        await run_git("remote", "get-url", "origin", cwd=mirror.path)
        == upstream.url + "\n"
    )
    assert not (mirror.path / ".git/FETCH_HEAD").exists()


async def test_concurrent_operations_keep_owner_credentials_separate(
    oauth: OAuthManager,
    owner: User,
    connection: BearerMcp,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other_owner = await a_user("other")
    other_id = uuid7()
    other_token = "second-owner-test-token"
    assert oauth.cipher is not None
    other_connection = BearerMcp(
        id=other_id,
        user_id=other_owner.id,
        name="Other",
        namespace="personal/github",
        url=GithubTentacle.upstream,
        encrypted_token=oauth.cipher.encrypt(
            other_token, context=f"mcp:{other_owner.id}:{other_id}"
        ),
    )
    async with async_session() as session:
        session.add(other_connection)
        await session.commit()
    projects: list[GithubProject] = []
    expected: dict[str, str] = {}
    for user, installed, token in (
        (owner, connection, TOKEN),
        (other_owner, other_connection, other_token),
    ):
        project = a_project(
            tmp_path / user.username,
            owner_id=user.id,
            remote_url=f"https://github.com/example/{user.username}.git",
        )
        assert isinstance(project, GithubProject)
        project.mcp_id = installed.id
        projects.append(project)
        expected[project.https_url] = (
            "Authorization: Basic "
            + b64encode(f"x-access-token:{token}".encode()).decode()
        )
    arrivals = 0
    concurrent = asyncio.Event()

    async def transfer(
        *args: str,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        isolated: bool = False,
    ) -> str:
        nonlocal arrivals
        arrivals += 1
        if arrivals == 2:
            concurrent.set()
        await asyncio.wait_for(concurrent.wait(), 5)
        url = args[-1]
        assert env == {"OCTOMATE_GITHUB_AUTHORIZATION": expected[url]}
        assert (
            f"--config-env=http.{url}.extraHeader=OCTOMATE_GITHUB_AUTHORIZATION" in args
        )
        assert isolated
        return ""

    monkeypatch.setattr("octomate.tentacles.github.ink.run_git", transfer)
    ink = GithubInk(oauth, endpoint=GithubTentacle.upstream)
    async with asyncio.TaskGroup() as tasks:
        for project in projects:
            tasks.create_task(ink.run(project, "ls-remote", project.https_url))
    assert "OCTOMATE_GITHUB_AUTHORIZATION" not in os.environ


async def test_multiple_connections_require_selection_before_storage_or_network(
    projects: ProjectManager,
    owner: User,
    connection: BearerMcp,
    upstream: GithubServer,
) -> None:
    other = BearerMcp(
        user_id=owner.id,
        namespace="work/github",
        name="Work",
        url=connection.url,
        encrypted_token="unselected-token-must-not-be-decrypted",
    )
    async with async_session() as session:
        session.add(other)
        await session.commit()
    with pytest.raises(GithubConnectionRequired):
        await projects.create(owner.id, name="repo", remote_url=REMOTE)
    assert not projects.volumes.host_storage.volumes_dir.exists()
    assert upstream.requests == []
    created = await projects.create(
        owner.id, name="repo", remote_url=REMOTE, mcp_id=connection.id
    )
    assert isinstance(created, GithubProject)
    assert created.mcp_id == connection.id


@pytest.mark.parametrize("status", [401, 403, 404, 302, 503])
async def test_upstream_refusal_cleans_up_and_does_not_forward_secrets_or_redirects(
    projects: ProjectManager,
    owner: User,
    connection: BearerMcp,
    upstream: GithubServer,
    status: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    upstream.status = status
    with pytest.raises(GitCommandError) as error:
        await projects.create(owner.id, name="repo", remote_url=REMOTE)
    assert len(upstream.requests) == 1
    assert TOKEN not in str(error.value) + caplog.text
    assert not list(projects.volumes.host_storage.volumes_dir.rglob(".git"))
    async with async_session() as session:
        assert await session.count(Project) == 0
        assert await session.count(Volume) == 0


async def test_oauth_rejection_fails_and_a_later_authorized_read_succeeds(
    projects: ProjectManager,
    owner: User,
    oauth: OAuthManager,
    upstream: GithubServer,
) -> None:
    instance = OAuthMcp(
        user_id=owner.id,
        name="OAuth",
        namespace="github",
        url=GithubTentacle.upstream,
    )
    grant_id = uuid7()
    assert oauth.cipher is not None
    grant = OAuthConnection(
        id=grant_id,
        user_id=owner.id,
        mcp_id=instance.id,
        connector_id="mcp",
        encrypted_tokens=oauth.cipher.encrypt(
            OAuthTokenPayload(
                flow="authorization_code", access_token=SecretStr(TOKEN)
            ).model_dump_json(),
            context=f"connection:{grant_id}",
        ),
    )
    async with async_session() as session:
        session.add(instance)
        await session.flush()
        session.add(grant)
        await session.commit()
    upstream.status = 401
    with pytest.raises(GitCommandError):
        await projects.create(owner.id, name="repo", remote_url=REMOTE)
    assert await oauth.connection_status(owner, "mcp", mcp_id=instance.id) == "active"
    upstream.status = 200
    project = await projects.create(owner.id, name="repo", remote_url=REMOTE)
    assert isinstance(project, GithubProject)
    assert project.mcp_id == instance.id


async def test_transfer_errors_redact_raw_and_encoded_credentials(
    projects: ProjectManager,
    owner: User,
    connection: BearerMcp,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    encoded = b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    monkeypatch.setattr(
        "octomate.tentacles.github.ink.run_git",
        AsyncMock(side_effect=GitCommandError(f"rejected {TOKEN} and {encoded}")),
    )
    with pytest.raises(GitCommandError) as error:
        await projects.create(owner.id, name="repo", remote_url=REMOTE)
    assert TOKEN not in str(error.value) + caplog.text
    assert encoded not in str(error.value) + caplog.text
    assert "[redacted]" in str(error.value)


@pytest.mark.parametrize("binding", ["missing", "foreign", "disabled"])
async def test_transport_rechecks_connection_ownership_and_availability(
    projects: ProjectManager,
    owner: User,
    connection: BearerMcp,
    upstream: GithubServer,
    tmp_path: Path,
    binding: Literal["missing", "foreign", "disabled"],
) -> None:
    if binding == "foreign":
        owner = await a_user("someone-else")
    project = a_project(tmp_path / "repo", owner_id=owner.id, remote_url=REMOTE)
    assert isinstance(project, GithubProject)
    project.mcp_id = None if binding == "missing" else connection.id
    if binding == "disabled":
        async with async_session() as session:
            stored = await session.get(BearerMcp, connection.id)
            assert stored is not None
            stored.enabled = False
            await session.commit()
    assert projects.github is not None
    with pytest.raises(PermissionError):
        await projects.github.clone(project, tmp_path / "clone")
    assert upstream.requests == []


async def test_cancellation_stops_clone_and_removes_its_partial_directory(
    projects: ProjectManager,
    owner: User,
    connection: BearerMcp,
    upstream: GithubServer,
) -> None:
    upstream.release.clear()
    task = asyncio.create_task(
        projects.create(owner.id, name="repo", remote_url=REMOTE)
    )
    await asyncio.wait_for(upstream.started.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    upstream.release.set()
    assert not list(projects.volumes.host_storage.volumes_dir.rglob(".git"))
    async with async_session() as session:
        assert await session.count(Project) == 0
        assert await session.count(Volume) == 0


@pytest.mark.parametrize(
    "remote",
    [
        "https://github.com/example/..",
        "https://github.com/example/%2e%2e",
        "https://github.com/example/repo\\other",
    ],
)
async def test_repository_urls_cannot_escape_the_selected_path(
    projects: ProjectManager,
    owner: User,
    connection: BearerMcp,
    upstream: GithubServer,
    remote: str,
) -> None:
    with pytest.raises(ValueError, match="Invalid GitHub repository"):
        await projects.create(owner.id, name="repo", remote_url=remote)
    assert upstream.requests == []
