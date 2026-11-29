"""FastMCP's skills protocol backed by the authenticated user's installations."""

from collections.abc import Awaitable, Callable
from uuid import UUID

from fastmcp.skills import SkillManifest
from fastmcp.skills.provider import SkillFileResource, SkillManifestProvider
from fastmcp.tools import Tool

from octomate.managers.gateway import OctomateSession
from octomate.managers.skills import SkillManager
from octomate.managers.user import UserManager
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
