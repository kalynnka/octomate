"""Owner-authorized GitHub reads through trusted Git subprocesses."""

from __future__ import annotations

import asyncio
from base64 import b64encode
from pathlib import Path

from pydantic import UUID7, SecretStr
from sqlalchemy import select

from octomate.database import async_session
from octomate.managers.oauth import OAuthManager
from octomate.schemas.mcp import BearerMcp, Mcp, McpServerSummary, OAuthMcp
from octomate.schemas.oauth import OAuthConnection
from octomate.schemas.project import GithubProject
from octomate.schemas.user import User
from octomate.schemas.volumes.git import GitCommandError, run_git

HTTP_GIT_FLAGS = (
    "-c",
    "protocol.https.allow=always",
    "-c",
    "http.followRedirects=false",
    "-c",
    "http.proxy=",
    "-c",
    "http.extraHeader=",
    "-c",
    "credential.helper=",
)


class GithubConnectionRequired(ValueError):
    """Creation needs the owner to choose among their eligible GitHub connections."""

    connections: list[McpServerSummary]

    def __init__(self, connections: list[McpServerSummary]) -> None:
        super().__init__("Select a GitHub connection")
        self.connections = connections


class GithubInk:
    """Prepare repositories with the owner's selected GitHub connection."""

    def __init__(
        self,
        oauth: OAuthManager,
        *,
        endpoint: str,
    ) -> None:
        self.oauth: OAuthManager = oauth
        self.endpoint: str = endpoint

    async def connections(
        self, owner_id: UUID7, *, mcp_id: UUID7 | None = None
    ) -> list[Mcp]:
        """Enabled official GitHub MCP installations with a stored credential.

        This lists choices without decrypting credentials or making provider calls.
        Repository access must still be verified by the Git transport.
        """
        authorized = select(OAuthConnection["mcp_id"]).where(
            OAuthConnection["user_id"] == owner_id,
            OAuthConnection["status"] == "active",
            OAuthConnection["mcp_id"].is_not(None),
        )
        eligible = select(BearerMcp["id"]).union_all(
            select(OAuthMcp["id"]).where(OAuthMcp["id"].in_(authorized))
        )
        async with async_session() as session:
            installations = await session.list(
                Mcp,
                expressions=[
                    Mcp["user_id"] == owner_id,
                    Mcp["enabled"].is_(True),
                    (Mcp["url"] == self.endpoint)
                    | Mcp["url"].startswith(f"{self.endpoint}/"),
                    ~Mcp["url"].contains("?"),
                    ~Mcp["url"].contains("#"),
                    Mcp["id"].in_(eligible),
                    *([Mcp["id"] == mcp_id] if mcp_id is not None else []),
                ],
                order_bys=[Mcp["id"].asc()],
                limit=None,
            )
        return list(installations)

    async def select_connection(
        self, owner_id: UUID7, mcp_id: UUID7 | None = None
    ) -> McpServerSummary:
        """Use an explicit owner-bound choice or the owner's sole eligible connection."""
        connections = [
            item.summary for item in await self.connections(owner_id, mcp_id=mcp_id)
        ]
        if not connections and mcp_id is not None:
            raise FileNotFoundError("GitHub connection not found")
        if not connections:
            raise ValueError(
                "Connect a GitHub MCP installation before creating a GitHub project"
            )
        if len(connections) != 1:
            raise GithubConnectionRequired(connections)
        return connections[0]

    async def run(
        self, project: GithubProject, *args: str, cwd: Path | None = None
    ) -> None:
        """Run trusted preparation with temporary, repository-scoped Git auth.

        The credential reaches only this subprocess environment, never command
        arguments, repository configuration, or the agent's environment.
        """
        url = project.https_url
        oauth = self.oauth
        if project.mcp_id is None:
            raise PermissionError(
                "Select a GitHub connection before accessing the repository"
            )
        connections = await self.connections(project.owner_id, mcp_id=project.mcp_id)
        installation = connections[0] if connections else None
        async with async_session() as session:
            user = await session.get(User, project.owner_id)
        if user is None or not isinstance(installation, BearerMcp | OAuthMcp):
            raise PermissionError("The selected GitHub connection is unavailable")
        if isinstance(installation, BearerMcp):
            if oauth.cipher is None:
                raise ValueError("GitHub credential encryption is not configured")
            token = SecretStr(
                oauth.cipher.decrypt(
                    installation.encrypted_token,
                    context=f"mcp:{user.id}:{installation.id}",
                )
            )
        else:
            token = await oauth.access_token(
                user, installation.tentacle_id or "mcp", mcp_id=installation.id
            )
            if token is None:
                raise PermissionError("Reconnect the selected GitHub connection")
        authorization = b64encode(
            f"x-access-token:{token.get_secret_value()}".encode()
        ).decode()
        try:
            async with asyncio.timeout(300):
                await run_git(
                    *HTTP_GIT_FLAGS,
                    f"--config-env=http.{url}.extraHeader=OCTOMATE_GITHUB_AUTHORIZATION",
                    *args,
                    cwd=cwd,
                    env={
                        "OCTOMATE_GITHUB_AUTHORIZATION": f"Authorization: Basic {authorization}"
                    },
                    isolated=True,
                )
        except GitCommandError as error:
            message = str(error).replace(token.get_secret_value(), "[redacted]")
            raise GitCommandError(
                message.replace(authorization, "[redacted]")
            ) from None

    async def clone(self, project: GithubProject, path: Path) -> None:
        """Clone with temporary authentication and retain the credential-free remote."""
        await self.run(
            project,
            "clone",
            "--template=",
            "--no-recurse-submodules",
            project.https_url,
            str(path),
        )
        await run_git("rev-parse", "--verify", "HEAD^{commit}", cwd=path, isolated=True)

    async def fetch(self, project: GithubProject, path: Path) -> None:
        """Refresh service-owned refs using the selected owner's connection."""
        await self.run(
            project,
            "fetch",
            "--prune",
            "--no-write-fetch-head",
            "--no-recurse-submodules",
            project.https_url,
            "+refs/heads/*:refs/remotes/origin/*",
            "+refs/tags/*:refs/tags/*",
            cwd=path,
        )
