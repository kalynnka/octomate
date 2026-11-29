"""Skill snapshots preserve file ownership and use storage only for requested bytes."""

from pathlib import Path
from unittest.mock import AsyncMock

import opendal
import pytest
from fastmcp import Skill as AuthoredSkill
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate.database import async_session
from octomate.managers.files import FileManager
from octomate.managers.skills import SkillManager
from octomate.schemas.files import File
from octomate.schemas.skills import Skill
from octomate.schemas.user import User
from tests.support.users import a_user


@pytest.fixture
async def owner(in_memory_engine: AsyncEngine) -> User:
    return await a_user()


@pytest.fixture
def manager(tmp_path: Path) -> SkillManager:
    return SkillManager(
        files=FileManager(
            storage=opendal.AsyncOperator("fs", root=str(tmp_path / "contents"))
        )
    )


@pytest.fixture
def authored() -> AuthoredSkill:
    return AuthoredSkill(
        name="review",
        description="Review code.",
        instructions="Read references/checklist.md.",
        files={
            "references/checklist.md": "Check ownership.\n",
            "examples/checklist.md": "Example review.\n",
        },
    )


async def test_snapshot_and_file_relationships_survive_manager_recreation(
    owner: User, manager: SkillManager, authored: AuthoredSkill
) -> None:
    installed = await manager.install(owner.id, authored)
    restored = SkillManager(files=FileManager(storage=manager.files.storage))
    [listed] = await restored.list(owner.id)
    assert listed.id == installed.id
    assert listed.manifest == authored.manifest
    async with async_session() as session:
        skill = await session.get(Skill, installed.id)
        assert skill is not None
        assert set(skill.files) == set(authored.files)
        for path, stored in skill.files.items():
            assert isinstance(stored, File)
            assert stored.owner_id == owner.id
            assert await restored.read(owner.id, skill.id, path) == authored.files[path]


async def test_listing_and_foreign_reads_do_not_access_content_storage(
    owner: User,
    manager: SkillManager,
    authored: AuthoredSkill,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    installed = await manager.install(owner.id, authored)
    other = await a_user("other")
    read = AsyncMock(side_effect=AssertionError("Unexpected content read"))
    monkeypatch.setattr(manager.files, "read", read)
    assert len(await manager.list(owner.id)) == 1
    assert await manager.list(other.id) == []
    with pytest.raises(FileNotFoundError):
        await manager.read(other.id, installed.id, "SKILL.md")
    with pytest.raises(FileNotFoundError):
        await manager.read(owner.id, installed.id, "../SKILL.md")
    read.assert_not_awaited()


async def test_failed_install_rolls_back_all_metadata_and_uploads(
    in_memory_engine: AsyncEngine,
    manager: SkillManager,
    authored: AuthoredSkill,
    tmp_path: Path,
) -> None:
    with pytest.raises(IntegrityError, match="FOREIGN KEY"):
        await manager.install(uuid7(), authored)
    async with async_session() as session:
        assert await session.list(Skill) == []
        assert await session.list(File) == []
    assert not [path for path in (tmp_path / "contents").rglob("*") if path.is_file()]


async def test_changed_stored_bytes_fail_snapshot_integrity(
    owner: User, manager: SkillManager, authored: AuthoredSkill
) -> None:
    installed = await manager.install(owner.id, authored)
    path = "references/checklist.md"
    stored = installed.files[path]
    await manager.files.storage.write(stored.key, b"x" * stored.size)
    with pytest.raises(ValueError, match="installed manifest"):
        await manager.read(owner.id, installed.id, path)


async def test_file_link_cannot_grant_access_to_another_owners_file(
    owner: User, manager: SkillManager, authored: AuthoredSkill
) -> None:
    alice = await manager.install(owner.id, authored)
    bob = await a_user("bob")
    other = await manager.install(bob.id, authored)
    path = "SKILL.md"
    async with async_session() as session:
        # Simulate a bad link while keeping the referenced file's real owner.
        foreign_skill = await session.get(Skill, other.id)
        own_skill = await session.get(Skill, alice.id)
        assert foreign_skill is not None
        assert own_skill is not None
        foreign_file = foreign_skill.files.pop(path)
        await session.flush()
        own_skill.files[path] = foreign_file
        await session.commit()
    with pytest.raises(FileNotFoundError):
        await manager.read(owner.id, alice.id, path)


@pytest.mark.parametrize("same_skill", [False, True])
async def test_stored_file_cannot_be_shared_between_paths_or_skills(
    owner: User, manager: SkillManager, authored: AuthoredSkill, same_skill: bool
) -> None:
    installed = await manager.install(owner.id, authored)
    async with async_session() as session:
        original = await session.get(Skill, installed.id)
        assert original is not None
        target = (
            original
            if same_skill
            else Skill(owner_id=owner.id, manifest=authored.manifest)
        )
        target.files["duplicate.md"] = original.files["SKILL.md"]
        session.add(target)
        with pytest.raises(IntegrityError, match="UNIQUE constraint failed"):
            await session.commit()
        await session.rollback()
