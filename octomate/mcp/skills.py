"""FastMCP's skills protocol backed by the authenticated user's installations."""

from collections.abc import Awaitable, Callable
from typing import Annotated, Literal
from uuid import UUID

from fastmcp import FastMCP
from fastmcp.dependencies import Depends
from fastmcp.exceptions import ToolError
from fastmcp.skills import SkillManifest
from fastmcp.skills.provider import SkillFileResource, SkillManifestProvider
from fastmcp.tools import Tool
from pydantic import UUID7, Field, WithJsonSchema

from octomate.managers.gateway import OctomateSession
from octomate.managers.skills import SkillManager
from octomate.schemas.skills import SkillFilePath, SkillInstallRequest, SkillPack


class InstalledSkillProvider(SkillManifestProvider):
    """Resolve ownership per request, including reads through a known resource URI."""

    def __init__(
        self,
        manager: SkillManager,
        resolve_session: Callable[[], Awaitable[OctomateSession]],
    ) -> None:
        super().__init__()
        self.manager: SkillManager = manager
        self.resolve_session: Callable[[], Awaitable[OctomateSession]] = resolve_session

    async def get_tasks(self) -> list[Tool]:
        """Skill files have no background tasks or startup-time caller identity."""
        return []

    async def load_manifests(self) -> dict[str, SkillManifest]:
        scope = await self.resolve_session()
        return {
            f"{skill.id}/{skill.manifest.frontmatter.name}": skill.manifest
            for skill in await self.manager.list(scope.owner_id)
        }

    async def read_file(self, resource: SkillFileResource) -> bytes:
        scope = await self.resolve_session()
        skill_id = UUID(resource.skill_path.split("/", 1)[0])
        return await self.manager.read(scope.owner_id, skill_id, resource.file_path)


def skills_mcp(
    resolve_session: Callable[[], Awaitable[OctomateSession]],
    *,
    manager: SkillManager,
) -> FastMCP:
    """Publish skill discovery, reads, installation, and removal for one owner."""
    server = FastMCP("skills")
    provider = InstalledSkillProvider(manager, resolve_session)
    server.add_provider(provider)

    @server.tool(
        name="skill_install",
        description=(
            "Install standard Agent Skills for the current user. Choose source "
            "vercel with the pasted npx skills add command, or source github "
            "with a public repository or skill directory URL. A repository command "
            "without --skill installs its skills as a pack; --skill <name> selects one. "
            "Alternatively pass prepared files including SKILL.md, using "
            "utf-8 or base64 encoding. Sources are fetched by sandboxed Git; pasted "
            "commands and skill scripts are never executed. Each call returns an owned "
            "pack containing all installed skill manifests and their individual IDs."
        ),
        annotations={"destructiveHint": False, "idempotentHint": False},
    )
    async def install(
        files: Annotated[
            dict[SkillFilePath, str] | None,
            Field(
                description=(
                    "Package-relative POSIX paths mapped to file contents, including "
                    "SKILL.md. Values are JSON strings containing UTF-8 text or "
                    "base64-encoded bytes, as selected by encoding."
                )
            ),
        ] = None,
        encoding: Annotated[
            Literal["utf-8", "base64"],
            Field(description="Content encoding used by every value in files."),
        ] = "utf-8",
        source: Annotated[
            SkillInstallRequest | None,
            Field(
                description="Explicit Vercel or GitHub source; mutually exclusive with files."
            ),
        ] = None,
        # Depends declares injection; FastMCP resolves it separately for each call.
        scope: OctomateSession = Depends(resolve_session),  # noqa: B008
    ) -> SkillPack:
        try:
            match files, source:
                case None, source if source is not None:
                    installed = await manager.install_from_github(
                        scope.owner_id, source
                    )
                case files, None if files is not None:
                    installed = await manager.install_files(
                        scope.owner_id, files, encoding
                    )
                case _:
                    raise ValueError("Provide exactly one of files or source")
        except ValueError as error:
            raise ToolError(str(error)) from error
        return installed

    @server.tool(
        name="skill_remove",
        description=(
            "Remove one installed skill and its stored files from the current user's "
            "account. Other skills in its pack remain installed; removing the last "
            "member also removes the empty pack. Use the individual skill ID returned "
            "by skill_install or embedded in its skill resource URI."
        ),
        annotations={"destructiveHint": True},
    )
    async def remove(
        skill_id: Annotated[
            UUID7,
            WithJsonSchema({"type": "string", "format": "uuid"}),
            Field(description="ID of the individual installed skill to remove."),
        ],
        scope: OctomateSession = Depends(resolve_session),  # noqa: B008
    ) -> str:
        try:
            await manager.delete(scope.owner_id, skill_id)
        except FileNotFoundError as error:
            raise ToolError(str(error)) from error
        return "Skill removed."

    return server
