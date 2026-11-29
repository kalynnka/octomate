"""Persist validated skills through the existing owned file store."""

import asyncio
import base64
import hashlib
import stat
from contextlib import AsyncExitStack
from dataclasses import dataclass
from io import BytesIO
from pathlib import PurePosixPath
from typing import Annotated, Literal
from urllib.parse import quote, unquote
from zipfile import BadZipFile, ZipFile

import httpx2
from arcanus.materia.sqlalchemy import noload
from fastapi import UploadFile
from fastmcp import Skill as AuthoredSkill
from pydantic import UUID7, Field, TypeAdapter
from typing_extensions import TypedDict

from octomate.database import async_session
from octomate.managers.base import Manager
from octomate.managers.files import FileManager
from octomate.mcp.transport import PublicMcpTransport
from octomate.schemas.skills import Skill, SkillFilePath, SkillInstallRequest


class GitHubCommit(TypedDict):
    sha: Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]


class GitHubTreeEntry(TypedDict):
    path: str
    mode: str
    type: Literal["blob", "tree", "commit"]


class GitHubTree(TypedDict):
    tree: list[GitHubTreeEntry]
    truncated: bool


GITHUB_COMMIT = TypeAdapter(GitHubCommit)
GITHUB_TREE = TypeAdapter(GitHubTree)


@dataclass
class SkillManager(Manager):
    """Store a complete snapshot before publishing its manifest to its owner.

    Callers supply a verified owner. Files are uploaded through FileManager and
    linked in one database transaction; failed installs clean up their uploads.
    Each installation receives a fresh identity, including same-name snapshots.
    """

    files: FileManager

    async def install_files(
        self,
        owner_id: UUID7,
        files: dict[SkillFilePath, str],
        encoding: Literal["utf-8", "base64"],
    ) -> Skill:
        """Decode a JSON mapping of package-relative paths to file contents.

        Values are strings because JSON cannot carry raw bytes: ``encoding``
        selects plain UTF-8 text or base64 for every file in the package.
        FastMCP validates the decoded package before any files are persisted.
        """
        contents = {
            path: base64.b64decode(content, validate=True)
            if encoding == "base64"
            else content.encode("utf-8")
            for path, content in files.items()
        }
        return await self.install(owner_id, AuthoredSkill.from_files(contents))

    async def install_archive(self, owner_id: UUID7, data: bytes) -> Skill:
        """Read one standard skill ZIP in memory, with no filesystem extraction."""
        try:
            with ZipFile(BytesIO(data)) as archive:
                entries = [entry for entry in archive.infolist() if not entry.is_dir()]
                paths = [entry.filename for entry in entries]
                if len(paths) != len(set(paths)):
                    raise ValueError("Skill ZIP contains duplicate file paths")
                if (
                    len(paths) > 512
                    or sum(entry.file_size for entry in entries) > 16 * 1024 * 1024
                ):
                    raise ValueError("A skill may contain at most 512 files and 16 MiB")
                if any(
                    stat.S_IFMT(entry.external_attr >> 16) not in {0, stat.S_IFREG}
                    or entry.flag_bits & 1
                    for entry in entries
                ):
                    raise ValueError(
                        "Skill ZIP must contain regular, unencrypted files"
                    )
                root = paths[0].split("/", 1)[0] if paths else ""
                prefix = "" if "SKILL.md" in paths else f"{root}/"
                if prefix and (
                    root in {"", ".", ".."}
                    or not all(path.startswith(prefix) for path in paths)
                ):
                    raise ValueError("Upload one skill directory containing SKILL.md")
                contents = {
                    entry.filename.removeprefix(prefix): archive.read(entry)
                    for entry in entries
                }
        except BadZipFile as error:
            raise ValueError("Upload a valid skill ZIP") from error
        authored = AuthoredSkill.from_files(contents)
        if prefix and prefix.removesuffix("/") != authored.name:
            raise ValueError("Skill directory name must match its SKILL.md name")
        return await self.install(owner_id, authored)

    async def download_file(
        self, client: httpx2.AsyncClient, url: str, remaining: int
    ) -> bytes:
        """Enforce the package byte budget while streaming one GitHub file."""
        async with client.stream("GET", url) as download:
            download.raise_for_status()
            data = bytearray()
            async for chunk in download.aiter_bytes():
                if len(data) + len(chunk) > remaining:
                    raise ValueError("A skill may contain at most 16 MiB")
                data.extend(chunk)
        return bytes(data)

    async def install_from_github(
        self, owner_id: UUID7, source: SkillInstallRequest
    ) -> Skill:
        """Snapshot a single public skill at one commit, without running its code."""
        parts = (source.url.path or "").strip("/").split("/")
        repository = "/".join(parts[:2]).removesuffix(".git")
        revision = unquote(parts[3]) if len(parts) >= 4 else "HEAD"
        directory = unquote("/".join(parts[4:]))
        if len(parts) >= 4 and parts[2] == "blob":
            directory = directory.removesuffix("SKILL.md").rstrip("/")
        prefix = f"{directory}/" if directory else ""
        api = f"https://api.github.com/repos/{repository}"
        async with httpx2.AsyncClient(
            transport=PublicMcpTransport(), trust_env=False, timeout=30
        ) as client:
            response = await client.get(f"{api}/commits/{quote(revision, safe='')}")
            response.raise_for_status()
            commit = GITHUB_COMMIT.validate_json(response.content)
            response = await client.get(
                f"{api}/git/trees/{commit['sha']}", params={"recursive": "1"}
            )
            response.raise_for_status()
            tree = GITHUB_TREE.validate_json(response.content)
            if tree["truncated"]:
                raise ValueError("GitHub returned an incomplete repository tree")
            entries = [item for item in tree["tree"] if item["path"].startswith(prefix)]
            if any(
                item["mode"] not in {"040000", "100644", "100755"} for item in entries
            ):
                raise ValueError(
                    "Skill directories cannot contain symlinks or submodules"
                )
            paths = [item["path"] for item in entries if item["type"] == "blob"]
            if f"{prefix}SKILL.md" not in paths:
                raise ValueError("Choose one skill directory containing SKILL.md")
            # Bound downloads before FastMCP validates the complete package.
            if len(paths) > 512:
                raise ValueError("A skill may contain at most 512 files")
            contents: dict[str, bytes] = {}
            remaining = 16 * 1024 * 1024
            for path in paths:
                url = f"https://raw.githubusercontent.com/{repository}/{commit['sha']}/{quote(path)}"
                data = await self.download_file(client, url, remaining)
                remaining -= len(data)
                contents[path.removeprefix(prefix)] = data
        authored = AuthoredSkill.from_files(contents)
        if directory and PurePosixPath(directory).name != authored.name:
            raise ValueError("Skill directory name must match its SKILL.md name")
        return await self.install(owner_id, authored)

    async def install(self, owner_id: UUID7, skill: AuthoredSkill) -> Skill:
        """Install an upstream-validated skill without executing any of its files."""
        installed = Skill(owner_id=owner_id, manifest=skill.manifest)
        async with AsyncExitStack() as uploads, async_session() as session:
            for path, data in skill.files.items():
                upload = UploadFile(BytesIO(data), filename=PurePosixPath(path).name)
                uploads.push_async_callback(upload.close)
                stored = await uploads.enter_async_context(
                    self.files.upload(upload, owner_id=owner_id)
                )
                installed.files[path] = stored
            session.add(installed)
            await session.commit()
        return installed

    async def list(self, owner_id: UUID7) -> list[Skill]:
        """Read manifests without loading file links or accessing content storage."""
        async with async_session() as session:
            return list(
                await session.list(
                    Skill,
                    expressions=[Skill["owner_id"] == owner_id],
                    options=[noload("*")],
                    order_bys=[Skill["id"]],
                    limit=None,
                )
            )

    async def get(self, owner_id: UUID7, skill_id: UUID7) -> Skill:
        """Look up one installation within its owner's catalog."""
        async with async_session() as session:
            skill = await session.one_or_none(
                Skill,
                expressions=[Skill["id"] == skill_id, Skill["owner_id"] == owner_id],
            )
        if skill is None:
            raise FileNotFoundError("Skill unavailable")
        return skill

    async def read(self, owner_id: UUID7, skill_id: UUID7, path: str) -> bytes:
        """Read an owned file and reject content that no longer matches its snapshot."""
        skill = await self.get(owner_id, skill_id)
        if path not in skill.manifest.files:
            raise FileNotFoundError("Skill file unavailable")
        stored = skill.files.get(path)
        if stored is None:
            raise FileNotFoundError("Skill file unavailable")
        data = await self.files.read(stored.id, owner_id=owner_id)
        expected = skill.manifest.files[path]
        if (
            len(data) != expected.size
            or f"sha256:{hashlib.sha256(data).hexdigest()}" != expected.digest
        ):
            raise ValueError("Skill file content differs from its installed manifest")
        return data

    async def delete(self, owner_id: UUID7, skill_id: UUID7) -> None:
        """Remove an owned installation and its exclusively owned stored files."""
        async with async_session() as session:
            skill = await session.one_or_none(
                Skill,
                expressions=[Skill["id"] == skill_id, Skill["owner_id"] == owner_id],
            )
            if skill is None:
                raise FileNotFoundError("Skill unavailable")
            file_ids = [stored.id for stored in skill.files.values()]
            await session.delete(skill)
            # Remove the restricting file links before FileManager deletes the files.
            await session.commit()
        async with asyncio.TaskGroup() as tasks:
            for file_id in file_ids:
                tasks.create_task(self.files.delete(file_id, owner_id=owner_id))
