"""Persist validated skills through the existing owned file store."""

import hashlib
from contextlib import AsyncExitStack
from dataclasses import dataclass
from io import BytesIO
from pathlib import PurePosixPath

from arcanus.materia.sqlalchemy import noload
from fastapi import UploadFile
from fastmcp import Skill as AuthoredSkill
from pydantic import UUID7

from octomate.database import async_session
from octomate.managers.base import Manager
from octomate.managers.files import FileManager
from octomate.schemas.skills import Skill


@dataclass
class SkillManager(Manager):
    """Store a complete snapshot before publishing its manifest to its owner.

    Callers supply a verified owner. Files are uploaded through FileManager and
    linked in one database transaction; failed installs clean up their uploads.
    Each installation receives a fresh identity, including same-name snapshots.
    """

    files: FileManager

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

    async def read(self, owner_id: UUID7, skill_id: UUID7, path: str) -> bytes:
        """Read an owned file and reject content that no longer matches its snapshot."""
        async with async_session() as session:
            skill = await session.one_or_none(
                Skill,
                expressions=[Skill["id"] == skill_id, Skill["owner_id"] == owner_id],
            )
        if skill is None or path not in skill.manifest.files:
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
