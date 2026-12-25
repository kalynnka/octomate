"""Persist validated skills through the existing owned file store."""

import asyncio
import base64
import builtins
import hashlib
import stat
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import PurePosixPath
from typing import Literal
from urllib.parse import unquote
from zipfile import BadZipFile, ZipFile

import httpx2
from arcanus import RelationCollection
from arcanus.materia.sqlalchemy import noload, selectinload
from fastapi import UploadFile
from fastmcp import Skill as AuthoredSkill
from pydantic import UUID7

from octomate.database import async_session
from octomate.managers.base import Manager
from octomate.managers.files import FileManager
from octomate.schemas.files import FileVariant
from octomate.schemas.skills import (
    ArchiveSkillSource,
    PreparedSkillSource,
    Skill,
    SkillFilePath,
    SkillInstallRequest,
    SkillPack,
    SkillSource,
    VercelSkillSource,
)
from octomate.skills.fetch import SkillFetcher


@dataclass
class SkillManager(Manager):
    """Store a complete snapshot before publishing its manifest to its owner.

    Callers supply a verified owner. Files are uploaded through FileManager and
    linked in one database transaction; failed installs clean up their uploads.
    Each installation receives a fresh identity, including same-name snapshots.
    """

    files: FileManager
    http_client: httpx2.AsyncClient
    fetcher: SkillFetcher = field(init=False)

    def __post_init__(self) -> None:
        self.fetcher = SkillFetcher(self.http_client)

    async def install_files(
        self,
        owner_id: UUID7,
        files: dict[SkillFilePath, str],
        encoding: Literal["utf-8", "base64"],
    ) -> SkillPack:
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
        authored = AuthoredSkill.from_files(contents)
        return await self.install_pack(
            owner_id, authored.name, [authored], source=PreparedSkillSource()
        )

    async def install_archive(self, owner_id: UUID7, data: bytes) -> SkillPack:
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
        return await self.install_pack(
            owner_id, authored.name, [authored], source=ArchiveSkillSource()
        )

    async def install_from_github(
        self, owner_id: UUID7, source: SkillInstallRequest
    ) -> SkillPack:
        """Snapshot selected public skills at one commit, without running their code."""
        if isinstance(source, VercelSkillSource):
            github, skill_name = source.resolve()
        else:
            github = source
            skill_name = None
        parts = (github.url.path or "").strip("/").split("/")
        repository = "/".join(parts[:2]).removesuffix(".git")
        revision = unquote(parts[3]) if len(parts) >= 4 else "HEAD"
        directory = unquote("/".join(parts[4:]))
        if len(parts) >= 4 and parts[2] == "blob":
            directory = directory.removesuffix("SKILL.md").rstrip("/")
        authored = await self.fetcher.fetch_skill(
            repository, revision, directory, skill_name
        )
        pack_name = (
            authored[0].name
            if len(authored) == 1
            else f"{repository}/{directory}".rstrip("/")
        )
        description = (
            authored[0].description
            if len(authored) == 1
            else await self.fetcher.fetch_repository_description(repository)
        )
        return await self.install_pack(
            owner_id, pack_name, authored, source=source, description=description
        )

    async def install_pack(
        self,
        owner_id: UUID7,
        name: str,
        skills: builtins.list[AuthoredSkill],
        *,
        source: SkillSource,
        description: str | None = None,
    ) -> SkillPack:
        """Publish all validated members together; any failure removes all uploads."""
        if not skills:
            raise ValueError("A skill pack must contain at least one skill")
        pack = SkillPack(
            owner_id=owner_id,
            name=name,
            description=description,
            source=source,
            skills=RelationCollection(),
        )
        pack.skills.extend(
            [
                Skill(
                    pack_id=pack.id,
                    owner_id=owner_id,
                    manifest=skill.manifest,
                )
                for skill in skills
            ]
        )
        contents = (
            (installed, path, data)
            for installed, skill in zip(pack.skills, skills, strict=True)
            for path, data in skill.files.items()
        )
        async with AsyncExitStack() as uploads:
            pending: list[tuple[Skill, str, asyncio.Task[FileVariant]]] = []
            async with asyncio.TaskGroup() as tasks:
                for installed, path, data in contents:
                    upload = UploadFile(
                        BytesIO(data), filename=PurePosixPath(path).name
                    )
                    uploads.push_async_callback(upload.close)
                    task = tasks.create_task(
                        uploads.enter_async_context(
                            self.files.upload(upload, owner_id=owner_id)
                        )
                    )
                    pending.append((installed, path, task))
            files = []
            for installed, path, task in pending:
                stored = task.result()
                installed.files[path] = stored
                files.append(stored)
            async with async_session() as session:
                await self.files.persist(session, *files)
                session.add(pack)
                await session.commit()
        return pack

    async def list_packs(self, owner_id: UUID7) -> builtins.list[SkillPack]:
        """Read owned packs and member manifests without loading their file links."""
        async with async_session() as session:
            return list(
                await session.list(
                    SkillPack,
                    expressions=[SkillPack["owner_id"] == owner_id],
                    options=[selectinload(SkillPack["skills"]).noload("*")],
                    order_bys=[SkillPack["id"]],
                    limit=None,
                )
            )

    async def list(self, owner_id: UUID7) -> builtins.list[Skill]:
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
            await session.flush()
            if not await session.count(
                Skill, expressions=[Skill["pack_id"] == skill.pack_id]
            ):
                pack = await session.get(SkillPack, skill.pack_id)
                if pack is None:
                    raise FileNotFoundError("Skill pack unavailable")
                await session.delete(pack)
            # Remove the restricting file links before FileManager deletes the files.
            await session.commit()
        async with asyncio.TaskGroup() as tasks:
            for file_id in file_ids:
                tasks.create_task(self.files.delete(file_id, owner_id=owner_id))

    async def delete_pack(self, owner_id: UUID7, pack_id: UUID7) -> None:
        """Remove an owned pack, all its members, and their exclusively owned files."""
        async with async_session() as session:
            pack = await session.one_or_none(
                SkillPack,
                expressions=[
                    SkillPack["id"] == pack_id,
                    SkillPack["owner_id"] == owner_id,
                ],
            )
            if pack is None:
                raise FileNotFoundError("Skill pack unavailable")
            file_ids = [
                stored.id for skill in pack.skills for stored in skill.files.values()
            ]
            await session.delete(pack)
            await session.commit()
        async with asyncio.TaskGroup() as tasks:
            for file_id in file_ids:
                tasks.create_task(self.files.delete(file_id, owner_id=owner_id))
