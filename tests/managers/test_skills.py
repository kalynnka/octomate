"""Skill snapshots preserve file ownership and use storage only for requested bytes."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path
from typing import Literal
from unittest.mock import AsyncMock, Mock
from uuid import UUID
from zipfile import ZipFile, ZipInfo

import httpx2
import opendal
import pytest
from fastapi import UploadFile
from fastmcp import Skill as AuthoredSkill
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate.database import async_session
from octomate.managers.files import FileManager
from octomate.managers.skills import SkillManager
from octomate.schemas.files import File, FileVariant
from octomate.schemas.skills import (
    ArchiveSkillSource,
    GitHubSkillSource,
    PreparedSkillSource,
    Skill,
    SkillPack,
    VercelSkillSource,
)
from octomate.schemas.user import User
from octomate.skills.fetch import GitFetchState, GitSkillFetcher
from tests.support.skills import github_skill, skill_zip
from tests.support.users import a_user


@pytest.fixture
async def owner(in_memory_engine: AsyncEngine) -> User:
    return await a_user()


@pytest.fixture
async def manager(tmp_path: Path) -> AsyncGenerator[SkillManager]:
    async with httpx2.AsyncClient() as client:
        yield SkillManager(
            files=FileManager(
                storage=opendal.AsyncOperator("fs", root=str(tmp_path / "contents"))
            ),
            http_client=client,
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


async def test_cached_fetcher_keeps_concurrent_downloads_isolated(
    manager: SkillManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetcher = manager.fetcher
    assert manager.fetcher is fetcher
    assert fetcher.http_client is manager.http_client
    git_fetcher = fetcher.git_fetcher
    assert fetcher.git_fetcher is git_fetcher
    roots: list[Path] = []
    barrier = asyncio.Barrier(2)

    async def fetch(
        self: GitSkillFetcher,
        state: GitFetchState,
        repository: str,
        revision: str,
        directory: str,
        name: str | None,
    ) -> list[AuthoredSkill]:
        assert self is git_fetcher
        assert state.received == 0
        roots.append(state.root)
        state.received = len(repository)
        marker = state.root / "repository"
        marker.write_text(repository)
        await barrier.wait()
        assert marker.read_text() == repository
        assert state.root == marker.parent
        assert state.received == len(repository)
        return [
            AuthoredSkill(
                name="review", description="Review code.", instructions="Review."
            )
        ]

    monkeypatch.setattr(GitSkillFetcher, "fetch", fetch)
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        for repository in ("first/skills", "second/skills"):
            tasks.create_task(fetcher.fetch_skill(repository, "HEAD", "", None))
    assert len(set(roots)) == 2
    assert all(not root.exists() for root in roots)
    assert not manager.http_client.is_closed


async def test_snapshot_and_file_relationships_survive_manager_recreation(
    owner: User, manager: SkillManager, authored: AuthoredSkill
) -> None:
    [installed] = (
        await manager.install_pack(
            owner.id, authored.name, [authored], source=PreparedSkillSource()
        )
    ).skills
    restored = SkillManager(
        files=FileManager(storage=manager.files.storage),
        http_client=manager.http_client,
    )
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
    [installed] = (
        await manager.install_pack(
            owner.id, authored.name, [authored], source=PreparedSkillSource()
        )
    ).skills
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
        await manager.install_pack(
            uuid7(), authored.name, [authored], source=PreparedSkillSource()
        )
    async with async_session() as session:
        assert await session.list(Skill) == []
        assert await session.list(SkillPack) == []
        assert await session.list(File) == []
    assert not [path for path in (tmp_path / "contents").rglob("*") if path.is_file()]


async def test_delete_removes_only_the_owners_skill_and_files(
    owner: User, manager: SkillManager, authored: AuthoredSkill, tmp_path: Path
) -> None:
    [installed] = (
        await manager.install_pack(
            owner.id, authored.name, [authored], source=PreparedSkillSource()
        )
    ).skills
    other = await a_user("other")
    [retained] = (
        await manager.install_pack(
            other.id, authored.name, [authored], source=PreparedSkillSource()
        )
    ).skills
    with pytest.raises(FileNotFoundError):
        await manager.delete(other.id, installed.id)
    assert await manager.read(owner.id, installed.id, "SKILL.md")

    await manager.delete(owner.id, installed.id)
    assert await manager.list(owner.id) == []
    assert await manager.list_packs(owner.id) == []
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


@pytest.mark.parametrize("remove_member", [False, True])
async def test_pack_members_keep_individual_reads_and_owner_isolation(
    owner: User,
    manager: SkillManager,
    authored: AuthoredSkill,
    tmp_path: Path,
    remove_member: bool,
) -> None:
    second = AuthoredSkill(name="ship", description="Ship code.", instructions="Ship.")
    pack = await manager.install_pack(
        owner.id, "Engineering", [authored, second], source=PreparedSkillSource()
    )
    installed_ids = {skill.id for skill in pack.skills}
    stored = [file for skill in pack.skills for file in skill.files.values()]
    assert len(installed_ids) == 2
    assert {skill.id for skill in await manager.list(owner.id)} == installed_ids
    restored = SkillManager(
        files=FileManager(storage=manager.files.storage),
        http_client=manager.http_client,
    )
    [listed] = await restored.list_packs(owner.id)
    assert listed.id == pack.id
    assert listed.name == "Engineering"
    assert listed.source == PreparedSkillSource()
    assert {skill.id for skill in listed.skills} == installed_ids
    assert all(skill.pack_id == pack.id for skill in listed.skills)
    assert all(not skill.files for skill in listed.skills)
    for skill, expected in zip(pack.skills, [authored, second], strict=True):
        assert (
            await restored.read(owner.id, skill.id, "SKILL.md")
            == expected.files["SKILL.md"]
        )

    other = await a_user("other")
    [retained] = (
        await manager.install_pack(
            other.id, authored.name, [authored], source=PreparedSkillSource()
        )
    ).skills
    assert [item.id for item in await manager.list_packs(other.id)] == [
        retained.pack_id
    ]
    with pytest.raises(FileNotFoundError):
        await manager.delete_pack(other.id, pack.id)
    if remove_member:
        await manager.delete(owner.id, pack.skills[0].id)
        [remaining] = await manager.list_packs(owner.id)
        assert [skill.id for skill in remaining.skills] == [pack.skills[1].id]
        await manager.delete(owner.id, pack.skills[1].id)
    else:
        await manager.delete_pack(owner.id, pack.id)
    assert await manager.list_packs(owner.id) == []
    assert await manager.list(owner.id) == []
    assert all(not (tmp_path / "contents" / file.key).exists() for file in stored)
    assert await manager.read(other.id, retained.id, "SKILL.md")
    with pytest.raises(FileNotFoundError):
        await manager.delete_pack(owner.id, pack.id)


async def test_pack_commit_failure_rolls_back_every_members_files(
    in_memory_engine: AsyncEngine,
    manager: SkillManager,
    authored: AuthoredSkill,
    tmp_path: Path,
) -> None:
    second = AuthoredSkill(name="ship", description="Ship code.", instructions="Ship.")
    with pytest.raises(IntegrityError, match="FOREIGN KEY"):
        await manager.install_pack(
            uuid7(), "Engineering", [authored, second], source=ArchiveSkillSource()
        )
    async with async_session() as session:
        assert await session.list(SkillPack) == []
        assert await session.list(Skill) == []
        assert await session.list(File) == []
    assert not [path for path in (tmp_path / "contents").rglob("*") if path.is_file()]


@pytest.mark.parametrize("outcome", ["success", "failure", "cancelled"])
async def test_pack_uploads_concurrently_before_opening_a_database_session(
    owner: User,
    manager: SkillManager,
    authored: AuthoredSkill,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outcome: Literal["success", "failure", "cancelled"],
) -> None:
    second = AuthoredSkill(name="ship", description="Ship code.", instructions="Ship.")
    total = len(authored.files) + len(second.files)
    started: list[UploadFile] = []
    completed = 0
    all_started = asyncio.Event()
    release = asyncio.Event()
    siblings_finished = asyncio.Event()
    blocked = asyncio.Event()
    upload = manager.files.upload
    session = Mock(wraps=async_session)
    monkeypatch.setattr("octomate.managers.skills.async_session", session)

    @asynccontextmanager
    async def controlled_upload(
        file: UploadFile, *, owner_id: UUID | None = None
    ) -> AsyncGenerator[FileVariant]:
        nonlocal completed
        started.append(file)
        if len(started) == total:
            all_started.set()
        await release.wait()
        assert not session.called
        if outcome != "success" and file is started[-1]:
            await siblings_finished.wait()
            if outcome == "failure":
                raise ValueError("Upload failed")
            blocked.set()
            await asyncio.Event().wait()
        async with upload(file, owner_id=owner_id) as stored:
            completed += 1
            if completed == total - 1:
                siblings_finished.set()
            yield stored

    monkeypatch.setattr(manager.files, "upload", controlled_upload)
    operation = asyncio.create_task(
        manager.install_pack(
            owner.id, "Engineering", [authored, second], source=PreparedSkillSource()
        )
    )
    try:
        await asyncio.wait_for(all_started.wait(), 5)
        session.assert_not_called()
        release.set()
        if outcome == "success":
            pack = await asyncio.wait_for(operation, 5)
            session.assert_called_once()
            assert completed == total
            assert len(pack.skills) == 2
        elif outcome == "failure":
            with pytest.raises(ExceptionGroup) as caught:
                await asyncio.wait_for(operation, 5)
            assert len(caught.value.exceptions) == 1
            assert isinstance(caught.value.exceptions[0], ValueError)
        else:
            await asyncio.wait_for(blocked.wait(), 5)
            operation.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(operation, 5)
    finally:
        if not operation.done():
            operation.cancel()
            await asyncio.gather(operation, return_exceptions=True)
    assert all(file.file.closed for file in started)
    if outcome == "success":
        return
    session.assert_not_called()
    async with async_session() as database_session:
        assert await database_session.list(SkillPack) == []
        assert await database_session.list(Skill) == []
        assert await database_session.list(File) == []
    assert not [path for path in (tmp_path / "contents").rglob("*") if path.is_file()]


@pytest.mark.parametrize("reload", [False, True])
async def test_pack_serialization_preserves_members_and_excludes_private_fields(
    owner: User, manager: SkillManager, authored: AuthoredSkill, reload: bool
) -> None:
    second = AuthoredSkill(name="ship", description="Ship code.", instructions="Ship.")
    pack = await manager.install_pack(
        owner.id, "Engineering", [authored, second], source=PreparedSkillSource()
    )
    if reload:
        [pack] = await manager.list_packs(owner.id)
    payload = pack.model_dump(mode="json")
    assert set(payload) == {
        "id",
        "name",
        "description",
        "source",
        "created_at",
        "skills",
    }
    assert [member["manifest"] for member in payload["skills"]] == [
        authored.manifest.model_dump(mode="json"),
        second.manifest.model_dump(mode="json"),
    ]
    for member in payload["skills"]:
        assert set(member) == {"id", "pack_id", "manifest", "created_at"}
    assert pack.owner_id == owner.id
    assert all(member.owner_id == owner.id for member in pack.skills)
    schema = SkillPack.model_json_schema(mode="serialization")
    assert set(schema["properties"]) == set(payload)
    assert set(schema["$defs"]["Skill"]["properties"]) == {
        "id",
        "pack_id",
        "manifest",
        "created_at",
    }
    assert "owner_id" in SkillPack.model_json_schema()["required"]


async def test_empty_pack_is_rejected_before_persistence(
    owner: User, manager: SkillManager
) -> None:
    with pytest.raises(ValueError, match="at least one skill"):
        await manager.install_pack(owner.id, "Empty", [], source=PreparedSkillSource())
    assert await manager.list_packs(owner.id) == []


async def test_pack_membership_cannot_grant_another_owner_access(
    owner: User, manager: SkillManager, authored: AuthoredSkill
) -> None:
    [own_skill] = (
        await manager.install_pack(
            owner.id, authored.name, [authored], source=PreparedSkillSource()
        )
    ).skills
    other = await a_user("other")
    [other_skill] = (
        await manager.install_pack(
            other.id, authored.name, [authored], source=PreparedSkillSource()
        )
    ).skills
    async with async_session() as session:
        skill = await session.get(Skill, own_skill.id)
        assert skill is not None
        skill.pack_id = other_skill.pack_id
        with pytest.raises(IntegrityError, match="FOREIGN KEY"):
            await session.commit()
        await session.rollback()
    assert await manager.read(owner.id, own_skill.id, "SKILL.md")


async def test_changed_stored_bytes_fail_snapshot_integrity(
    owner: User, manager: SkillManager, authored: AuthoredSkill
) -> None:
    [installed] = (
        await manager.install_pack(
            owner.id, authored.name, [authored], source=PreparedSkillSource()
        )
    ).skills
    path = "references/checklist.md"
    stored = installed.files[path]
    await manager.files.storage.write(stored.key, b"x" * stored.size)
    with pytest.raises(ValueError, match="installed manifest"):
        await manager.read(owner.id, installed.id, path)


async def test_file_link_cannot_grant_access_to_another_owners_file(
    owner: User, manager: SkillManager, authored: AuthoredSkill
) -> None:
    [alice] = (
        await manager.install_pack(
            owner.id, authored.name, [authored], source=PreparedSkillSource()
        )
    ).skills
    bob = await a_user("bob")
    [other] = (
        await manager.install_pack(
            bob.id, authored.name, [authored], source=PreparedSkillSource()
        )
    ).skills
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
    [installed] = (
        await manager.install_pack(
            owner.id, authored.name, [authored], source=PreparedSkillSource()
        )
    ).skills
    async with async_session() as session:
        original = await session.get(Skill, installed.id)
        assert original is not None
        target = (
            original
            if same_skill
            else Skill(
                pack_id=original.pack_id, owner_id=owner.id, manifest=authored.manifest
            )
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
    [installed] = (
        await manager.install_from_github(
            owner.id,
            GitHubSkillSource.model_validate(
                {
                    "source": "github",
                    "url": f"https://github.com/example/skills/{suffix}",
                }
            ),
        )
    ).skills
    assert installed.manifest == authored.manifest
    assert len(requests) == len(authored.files)
    for path, data in authored.files.items():
        assert await manager.read(owner.id, installed.id, path) == data


@pytest.mark.parametrize(
    "command",
    [
        "npx skills add example/skills",
        "npx skills@latest add example/skills",
        "npx --yes skills@latest add https://github.com/example/skills --yes --copy",
        None,
    ],
)
async def test_repository_install_keeps_every_skill_in_one_pack(
    owner: User,
    manager: SkillManager,
    authored: AuthoredSkill,
    monkeypatch: pytest.MonkeyPatch,
    command: str | None,
) -> None:
    second = AuthoredSkill(
        name="ship",
        description="Ship code.",
        instructions="Ship.",
        files={"scripts/ship.py": b"print('ship')"},
    )
    reads = github_skill(monkeypatch, authored, other_skills={"skills/ship": second})
    source = (
        VercelSkillSource(source="vercel", command=command)
        if command is not None
        else GitHubSkillSource.model_validate(
            {"source": "github", "url": "https://github.com/example/skills"}
        )
    )
    pack = await manager.install_from_github(owner.id, source)
    assert pack.name == "example/skills"
    assert pack.description == "Skills for reviewing and shipping code."
    assert (await manager.list_packs(owner.id))[0].description == pack.description
    assert pack.source == source
    assert [skill.manifest for skill in pack.skills] == [
        authored.manifest,
        second.manifest,
    ]
    for installed, expected in zip(pack.skills, [authored, second], strict=True):
        assert installed.pack_id == pack.id
        for path, data in expected.files.items():
            assert await manager.read(owner.id, installed.id, path) == data
    assert len(reads) == len(authored.files) + len(second.files)
    assert "unrelated.txt" not in reads


async def test_repository_pack_applies_limits_to_all_members_before_reading_blobs(
    owner: User, manager: SkillManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    skills = [
        AuthoredSkill(
            name=name,
            description="Check code.",
            instructions="Check.",
            files={f"references/{index}.md": b"Check." for index in range(256)},
        )
        for name in ("review", "ship")
    ]
    reads = github_skill(
        monkeypatch, skills[0], other_skills={"skills/ship": skills[1]}
    )
    with pytest.raises(ValueError, match="512 files"):
        await manager.install_from_github(
            owner.id,
            VercelSkillSource(source="vercel", command="npx skills add example/skills"),
        )
    assert reads == []
    assert await manager.list_packs(owner.id) == []


async def test_repository_without_skills_is_rejected(
    owner: User, manager: SkillManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(GitSkillFetcher, "run", AsyncMock(return_value=b""))
    with pytest.raises(ValueError, match=r"No skills containing SKILL\.md"):
        await manager.install_from_github(
            owner.id,
            VercelSkillSource(source="vercel", command="npx skills add example/skills"),
        )
    assert await manager.list_packs(owner.id) == []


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
    [installed] = (
        await manager.install_archive(owner.id, skill_zip(authored, prefix))
    ).skills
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
    [installed] = (
        await manager.install_from_github(
            owner.id,
            VercelSkillSource(source="vercel", command=command),
        )
    ).skills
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
    [installed] = (
        await manager.install_from_github(
            owner.id,
            GitHubSkillSource.model_validate(
                {
                    "source": "github",
                    "url": "https://github.com/example/skills/tree/main/skills/review",
                }
            ),
        )
    ).skills
    assert installed.manifest == authored.manifest
    assert len(requests) == len(authored.files)
