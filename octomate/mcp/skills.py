"""FastMCP's skills protocol backed by the authenticated user's installations."""

from collections.abc import Awaitable, Callable
from typing import Annotated, Literal
from uuid import UUID

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.skills import SkillManifest
from fastmcp.skills.provider import SkillFileResource, SkillManifestProvider
from fastmcp.tools import Tool
from pydantic import Field

from octomate.managers.gateway import OctomateSession
from octomate.managers.skills import SkillManager
from octomate.managers.user import UserManager
from octomate.schemas.skills import SkillFilePath, SkillInfo
from octomate.schemas.user import User


class InstalledSkillProvider(SkillManifestProvider):
    """Resolve ownership per request, including reads through a known resource URI."""

    def __init__(
        self,
        manager: SkillManager,
        users: UserManager,
        resolve_session: Callable[[], Awaitable[OctomateSession]],
    ) -> None:
        super().__init__()
        self.manager: SkillManager = manager
        self.users: UserManager = users
        self.resolve_session: Callable[[], Awaitable[OctomateSession]] = resolve_session

    async def get_tasks(self) -> list[Tool]:
        """Skill files have no background tasks or startup-time caller identity."""
        return []

    async def owner(self) -> User | None:
        scope = await self.resolve_session()
        if scope.user_profile is None:
            return None
        return await self.users.owner(scope.user_profile)

    async def load_manifests(self) -> dict[str, SkillManifest]:
        owner = await self.owner()
        if owner is None:
            return {}
        return {
            f"{skill.id}/{skill.manifest.frontmatter.name}": skill.manifest
            for skill in await self.manager.list(owner.id)
        }

    async def read_file(self, resource: SkillFileResource) -> bytes:
        owner = await self.owner()
        if owner is None:
            raise FileNotFoundError("Skill file unavailable")
        skill_id = UUID(resource.skill_path.split("/", 1)[0])
        return await self.manager.read(owner.id, skill_id, resource.file_path)


def skills_mcp(
    resolve_session: Callable[[], Awaitable[OctomateSession]],
    *,
    manager: SkillManager,
    users: UserManager,
) -> FastMCP:
    """Publish skills and one installation tool under the same caller identity."""
    server = FastMCP("skills")
    provider = InstalledSkillProvider(manager, users, resolve_session)
    server.add_provider(provider)

    @server.tool(
        name="skill_install",
        description=(
            "Install one prepared standard Agent Skill for the current user. Pass "
            "files keyed by relative POSIX paths, including the complete SKILL.md "
            "with name and description frontmatter. Prepare files from any source "
            "yourself. Use utf-8 for text or base64 for every file when the package "
            "includes binary content. Does not execute scripts or install CLI "
            "dependencies. Each call creates a separate installation."
        ),
        annotations={"destructiveHint": False, "idempotentHint": False},
    )
    async def install(
        files: Annotated[
            dict[SkillFilePath, str],
            Field(
                description=(
                    "Package-relative POSIX paths mapped to file contents, including "
                    "SKILL.md. Values are JSON strings containing UTF-8 text or "
                    "base64-encoded bytes, as selected by encoding."
                )
            ),
        ],
        encoding: Annotated[
            Literal["utf-8", "base64"],
            Field(description="Content encoding used by every value in files."),
        ] = "utf-8",
    ) -> SkillInfo:
        owner = await provider.owner()
        if owner is None:
            raise ToolError("Skill installation requires a registered user")
        try:
            installed = await manager.install_files(owner.id, files, encoding)
        except ValueError as error:
            raise ToolError(str(error)) from error
        return SkillInfo.model_validate(installed)

    return server
