"""Skill snapshots preserve file ownership and use storage only for requested bytes."""

from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock
from zipfile import ZipFile, ZipInfo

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
from octomate.schemas.skills import GitHubSkillSource, Skill, VercelSkillSource
from octomate.schemas.user import User
from tests.support.skills import github_skill, skill_zip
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


async def test_delete_removes_only_the_owners_skill_and_files(
    owner: User, manager: SkillManager, authored: AuthoredSkill, tmp_path: Path
) -> None:
    installed = await manager.install(owner.id, authored)
    other = await a_user("other")
    retained = await manager.install(other.id, authored)
    with pytest.raises(FileNotFoundError):
        await manager.delete(other.id, installed.id)
    assert await manager.read(owner.id, installed.id, "SKILL.md")

    await manager.delete(owner.id, installed.id)
    assert await manager.list(owner.id) == []
    async with async_session() as session:
        remaining = await session.list(File, limit=None)
        assert {file.id for file in remaining} == {
            file.id for file in retained.files.values()
        }
    for file in installed.files.values():
        assert not (tmp_path / "contents" / file.key).exists()
    assert await manager.read(other.id, retained.id, "SKILL.md")
    with pytest.raises(FileNotFoundError):
        await manager.delete(owner.id, installed.id)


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


@pytest.mark.parametrize(
    "suffix", ["tree/main/skills/review", "blob/main/skills/review/SKILL.md"]
)
async def test_github_install_downloads_only_the_selected_skill_at_one_commit(
    owner: User,
    manager: SkillManager,
    authored: AuthoredSkill,
    monkeypatch: pytest.MonkeyPatch,
    suffix: str,
) -> None:
    requests = github_skill(monkeypatch, authored)
    installed = await manager.install_from_github(
        owner.id,
        GitHubSkillSource.model_validate(
            {"source": "github", "url": f"https://github.com/example/skills/{suffix}"}
        ),
    )
    assert installed.manifest == authored.manifest
    assert len(requests) == len(authored.files)
    for path, data in authored.files.items():
        assert await manager.read(owner.id, installed.id, path) == data


@pytest.mark.parametrize("mode", ["120000", "160000"])
@pytest.mark.parametrize("select_by_name", [False, True])
async def test_github_refuses_special_files_before_reading_blobs(
    owner: User,
    manager: SkillManager,
    authored: AuthoredSkill,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    select_by_name: bool,
) -> None:
    requests = github_skill(monkeypatch, authored, mode=mode)
    with pytest.raises(
        ValueError,
        match=r"symlinks or submodules|incomplete repository tree|regular files|found 0",
    ):
        await manager.install_from_github(
            owner.id,
            VercelSkillSource(
                source="vercel", command="npx skills add example/skills --skill review"
            )
            if select_by_name
            else GitHubSkillSource.model_validate(
                {
                    "source": "github",
                    "url": "https://github.com/example/skills/tree/main/skills/review",
                }
            ),
        )
    assert not requests
    assert await manager.list(owner.id) == []


@pytest.mark.parametrize("prefix", ["", "review/"])
async def test_zip_install_preserves_standard_package_files(
    owner: User,
    manager: SkillManager,
    authored: AuthoredSkill,
    prefix: str,
) -> None:
    installed = await manager.install_archive(owner.id, skill_zip(authored, prefix))
    assert installed.manifest == authored.manifest


@pytest.mark.parametrize("bad_path", ["../outside.txt", "/outside.txt", "link"])
async def test_zip_rejects_traversal_and_symlinks(
    owner: User,
    manager: SkillManager,
    authored: AuthoredSkill,
    bad_path: str,
) -> None:
    contents = BytesIO(skill_zip(authored))
    with ZipFile(contents, "a") as archive:
        info = ZipInfo(bad_path)
        if bad_path == "link":
            info.external_attr = 0o120777 << 16
        archive.writestr(info, "outside")
    with pytest.raises(
        ValueError, match=r"relative POSIX|invalid segment|regular, unencrypted"
    ):
        await manager.install_archive(owner.id, contents.getvalue())
    assert await manager.list(owner.id) == []


@pytest.mark.parametrize(
    "files",
    [
        {"plugin.json": "{}"},
        {"SKILL.md": "Missing frontmatter"},
        {"SKILL.md": "---\nname: BAD NAME\ndescription: test\n---\n"},
    ],
)
async def test_agent_prepared_files_must_be_a_standard_skill(
    owner: User,
    manager: SkillManager,
    files: dict[str, str],
) -> None:
    with pytest.raises(ValueError, match=r"SKILL\.md|name"):
        await manager.install_files(owner.id, files, "utf-8")
    assert await manager.list(owner.id) == []


@pytest.mark.parametrize(
    "command",
    [
        "npx skills add example/skills --skill review",
        "npx -y skills@latest add example/skills -s 'review' --copy --yes",
        "npx skills add https://github.com/example/skills --skill review",
        "npx skills add https://github.com/example/skills/tree/main/skills --skill review",
    ],
)
async def test_vercel_source_selects_frontmatter_name_and_preserves_package(
    command: str,
    owner: User,
    manager: SkillManager,
    authored: AuthoredSkill,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests = github_skill(
        monkeypatch,
        authored,
        directory="skills/different-directory-name",
        other_skills={
            "skills/other": AuthoredSkill(
                name="other",
                description="Another skill.",
                instructions="Other instructions.",
                files={"assets/private.bin": b"\x00\xff"},
            )
        },
    )
    installed = await manager.install_from_github(
        owner.id,
        VercelSkillSource(source="vercel", command=command),
    )
    assert installed.manifest == authored.manifest
    for path, data in authored.files.items():
        assert await manager.read(owner.id, installed.id, path) == data
    assert len(requests) == 2 + len(authored.files)
    assert not any("private.bin" in request for request in requests)


@pytest.mark.parametrize("name", ["review", "missing"])
async def test_vercel_selection_rejects_ambiguous_or_missing_names(
    owner: User,
    manager: SkillManager,
    authored: AuthoredSkill,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    requests = github_skill(
        monkeypatch, authored, other_skills={"other/review": authored}
    )
    with pytest.raises(ValueError, match="Expected one skill"):
        await manager.install_from_github(
            owner.id,
            VercelSkillSource(
                source="vercel", command=f"npx skills add example/skills --skill {name}"
            ),
        )
    assert len(requests) == 2
    assert await manager.list(owner.id) == []


async def test_github_directory_selects_package_without_name_discovery(
    owner: User,
    manager: SkillManager,
    authored: AuthoredSkill,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests = github_skill(
        monkeypatch, authored, other_skills={"other/review": authored}
    )
    installed = await manager.install_from_github(
        owner.id,
        GitHubSkillSource.model_validate(
            {
                "source": "github",
                "url": "https://github.com/example/skills/tree/main/skills/review",
            }
        ),
    )
    assert installed.manifest == authored.manifest
    assert len(requests) == len(authored.files)
