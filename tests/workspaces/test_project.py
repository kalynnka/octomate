"""Persisted user projects and native working-directory resolution."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate.database import async_session
from octomate.managers.project import ProjectManager
from octomate.managers.thread import ThreadManager
from octomate.managers.user import UserManager
from octomate.nerve import Nerve
from octomate.schemas.project import (
    GithubProject,
    Project,
    ProjectAdapter,
)
from octomate.schemas.thread import Thread, ThreadKey
from octomate.schemas.user import User
from tests.support.managers import PROJECT_OWNER_ID, a_project, a_registry
from tests.support.users import a_user


@pytest.fixture(autouse=True)
async def _db(in_memory_engine: AsyncEngine) -> None:
    async with async_session() as session:
        session.add(User(id=PROJECT_OWNER_ID, username="project-owner"))
        await session.commit()


def directory(path: Path) -> Path:
    """A root need not exist, but a test about resolving one wants it real, since
    both sides are resolved before they are compared."""
    path.mkdir(parents=True, exist_ok=True)
    return path


async def find_project(name: str) -> Project | None:
    async with async_session() as session:
        return await session.one_or_none(
            Project,
            expressions=[Project["name"] == name],
        )


async def test_a_cwd_under_no_registered_root_resolves_to_nothing(
    tmp_path: Path,
) -> None:
    manager = await a_registry(a_project(directory(tmp_path / "inky")))

    assert await manager.resolve(tmp_path / "elsewhere") is None


async def test_a_cwd_under_a_registered_root_resolves_to_that_project(
    tmp_path: Path,
) -> None:
    root = directory(tmp_path / "inky")
    manager = await a_registry(a_project(root))

    assert await manager.resolve(root / "octomate" / "managers") == "inky"


async def test_the_root_itself_resolves(tmp_path: Path) -> None:
    root = directory(tmp_path / "inky")
    manager = await a_registry(a_project(root))

    assert await manager.resolve(root) == "inky"


async def test_resolving_registers_nothing(tmp_path: Path) -> None:
    # Sessions stopped registering projects, so resolution is a pure read —
    # a miss mints no project, and a hit does not duplicate one.
    project = a_project(directory(tmp_path / "inky"))
    manager = await a_registry(project)

    assert await manager.resolve(tmp_path / "elsewhere") is None
    assert await manager.resolve(tmp_path / "inky" / "src") == "inky"

    assert {stored.id for stored in await manager.list()} == {project.id}
    assert await find_project("elsewhere") is None


async def test_nested_roots_resolve_to_the_deeper_project(tmp_path: Path) -> None:
    # A monorepo and a package inside it are both projects; the specific one wins.
    mono = directory(tmp_path / "octoverse")
    manager = await a_registry(a_project(mono), a_project(directory(mono / "inky")))

    assert await manager.resolve(mono / "inky" / "octomate") == "inky"
    assert await manager.resolve(mono / "kraken") == "octoverse"


async def test_a_cwd_under_an_extra_root_resolves(tmp_path: Path) -> None:
    manager = await a_registry(
        a_project(
            directory(tmp_path / "inky"),
            extra_roots=[directory(tmp_path / "vscode")],
        )
    )

    assert await manager.resolve(tmp_path / "vscode" / "User") == "inky"


async def test_a_root_written_with_a_tilde_expands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # pydantic keeps `~/...` literal, so an unexpanded root would match nothing.
    monkeypatch.setenv("HOME", str(tmp_path))
    directory(tmp_path / "Projects" / "inky")
    manager = await a_registry(a_project(Path("~/Projects/inky")))

    assert await manager.resolve(tmp_path / "Projects" / "inky" / "octomate") == "inky"


async def test_a_relative_root_is_made_absolute() -> None:
    # A relative root would otherwise hang off wherever Octomate was started.
    project = a_project(Path("octomate"))

    assert project.root == Path.cwd() / "octomate"


async def test_a_root_written_as_a_url_is_refused() -> None:
    # `Path("file:///srv/inky")` is a real relative path that matches nothing, so a
    # url has to be refused rather than quietly converted.
    # Validated from a string: `PurePath` collapses `://` to `:/`, so a `Path` built
    # first would have hidden the scheme before the check could see it.
    with pytest.raises(ValidationError, match="a root is a plain local path"):
        Project.model_validate({"root": "file:///srv/inky"})


async def test_the_filesystem_root_is_refused() -> None:
    # It is a directory and it exists, but it has no name to be called by — the one
    # case that would leave a project unnameable.
    with pytest.raises(ValidationError, match="is the filesystem root"):
        Project(
            owner_id=PROJECT_OWNER_ID,
            root=Path("/"),
        )


async def test_a_github_project_round_trips(tmp_path: Path) -> None:
    remote_url = "git@github.com:octoverse/inky.git"
    await a_registry(
        GithubProject(
            owner_id=PROJECT_OWNER_ID,
            root=tmp_path / "inky",
            remote_url=remote_url,
        )
    )

    stored = await find_project("inky")
    assert isinstance(stored, GithubProject)
    assert stored.remote_url == remote_url
    assert stored.kind == "github"


async def test_a_local_project_round_trips_without_a_remote(tmp_path: Path) -> None:
    await a_registry(Project(owner_id=PROJECT_OWNER_ID, root=tmp_path / "inky"))

    stored = await find_project("inky")
    assert type(stored) is Project
    assert stored.kind == "project"
    assert stored.root == tmp_path / "inky"
    assert "remote_url" not in stored.model_dump()


async def test_a_root_containing_a_space_is_stored_verbatim(tmp_path: Path) -> None:
    # It was percent-encoded while roots were urls; nothing encodes it now.
    root = directory(tmp_path / "Application Support" / "Code")
    project = a_project(root, name="vscode")
    manager = await a_registry(project)

    stored = await manager.get("vscode")
    assert stored is not None
    assert stored.root == root
    assert await manager.resolve(root / "User") == "vscode"


async def test_a_symlinked_cwd_resolves_to_the_real_root(tmp_path: Path) -> None:
    # `is_relative_to` is lexical, so both sides have to be resolved first.
    root = tmp_path / "real"
    (root / "octomate").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(root)
    manager = await a_registry(a_project(root, name="inky"))

    assert await manager.resolve(link / "octomate") == "inky"


async def test_a_symlinked_root_resolves(tmp_path: Path) -> None:
    real = tmp_path / "real"
    (real / "octomate").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(real)
    manager = await a_registry(a_project(link, name="inky"))

    assert await manager.resolve(real / "octomate") == "inky"


async def test_a_root_reached_through_a_symlinked_tmp_resolves(tmp_path: Path) -> None:
    real = tmp_path / "private" / "tmp"
    real.mkdir(parents=True)
    link = tmp_path / "tmp"
    link.symlink_to(real, target_is_directory=True)
    manager = await a_registry(a_project(link, name="scratch"))

    assert await manager.resolve(link / "whatever") == "scratch"
    assert await manager.resolve(real / "whatever") == "scratch"


async def test_a_root_that_is_not_on_disk_still_resolves(tmp_path: Path) -> None:
    # A project outlives the directory it was found at, and the same type rehydrates
    # every row — so one deleted checkout must not stop the registry loading.
    manager = await a_registry(a_project(tmp_path / "deleted"))

    assert await manager.resolve(tmp_path / "deleted" / "src") == "deleted"


async def test_a_new_manager_reads_every_row_without_preloading(tmp_path: Path) -> None:
    root = directory(tmp_path / "inky")
    project = a_project(root)
    await a_registry(project)

    fresh = ProjectManager()

    assert {stored.id for stored in await fresh.list()} == {project.id}
    assert await fresh.resolve(root / "octomate") == "inky"


async def test_get_and_list_read_the_database(tmp_path: Path) -> None:
    manager = await a_registry(
        a_project(directory(tmp_path / "inky")),
        a_project(directory(tmp_path / "kraken")),
    )

    inky = await manager.get("inky")
    assert inky is not None
    assert inky.root == tmp_path / "inky"
    assert {project.name for project in await manager.list()} == {"inky", "kraken"}


async def test_get_is_none_for_a_name_nothing_is_registered_as(tmp_path: Path) -> None:
    manager = await a_registry(a_project(directory(tmp_path / "inky")))

    assert await manager.get("kraken") is None


async def test_existing_managers_see_new_projects_without_reloading(
    tmp_path: Path,
) -> None:
    manager = ProjectManager()
    assert await manager.get("inky") is None
    assert await manager.list() == []
    assert await manager.resolve(tmp_path / "inky") is None

    project = a_project(tmp_path / "inky")
    await a_registry(project)

    stored = await manager.get("inky")
    assert stored is not None
    assert stored.id == project.id
    assert {stored.id for stored in await manager.list()} == {project.id}
    assert await manager.resolve(project.root) == "inky"


async def test_same_named_projects_remain_distinct(tmp_path: Path) -> None:
    other = await a_user("other-project-owner")
    first = a_project(tmp_path / "first", name="same")
    second = a_project(tmp_path / "second", name="same", owner_id=other.id)
    manager = await a_registry(first, second)

    assert {project.id for project in await manager.list()} == {first.id, second.id}
    assert await manager.resolve(first.root) == first.name
    assert await manager.resolve(second.root) == second.name
    assert await manager.get("same") is None


async def test_a_project_is_named_after_its_root_directory(tmp_path: Path) -> None:
    manager = await a_registry(a_project(directory(tmp_path / "octoverse" / "kraken")))

    assert [project.name for project in await manager.list()] == ["kraken"]


async def test_an_empty_registry_resolves_nothing(tmp_path: Path) -> None:
    manager = await a_registry()

    assert await manager.resolve(tmp_path) is None
    assert await manager.list() == []


async def a_work_thread(project: Project | None) -> Thread:
    """A thread of the one kind that carries a project, attributed or not."""
    return await ThreadManager(nerve=Nerve(), users=UserManager()).ensure(
        ThreadKey(
            channel_tentacle_id="test",
            chat_type="thread",
            chat_id="chat",
            channel_thread_id=f"t-{project.id if project else 'none'}",
        ),
        project=project,
    )


async def test_a_threads_project_is_the_registered_one(tmp_path: Path) -> None:
    registry = await a_registry(a_project(directory(tmp_path / "inky")))
    thread = await a_work_thread(await registry.get("inky"))

    resolved = await registry.of(thread)
    assert resolved is not None
    assert resolved.id == thread.project_id


async def test_threads_keep_their_same_named_projects(tmp_path: Path) -> None:
    other = await a_user("other-project-owner")
    first = a_project(tmp_path / "first", name="same")
    second = a_project(tmp_path / "second", name="same", owner_id=other.id)
    registry = await a_registry(first, second)
    first_thread = await a_work_thread(first)
    second_thread = await a_work_thread(second)

    first_resolved = await registry.of(first_thread)
    second_resolved = await registry.of(second_thread)
    assert first_resolved is not None
    assert second_resolved is not None
    assert first_resolved.id == first.id
    assert second_resolved.id == second.id

    async with async_session() as session:
        stored = await session.get(Project, first.id)
        assert stored is not None
        stored.enabled = False
        await session.commit()

    assert await registry.of(first_thread) is None
    remaining = await registry.of(second_thread)
    assert remaining is not None
    assert remaining.id == second.id
    assert await registry.resolve(first.root) is None
    assert await registry.resolve(second.root) == second.name


async def test_renaming_a_project_preserves_thread_resolution(tmp_path: Path) -> None:
    project = a_project(tmp_path / "inky")
    registry = await a_registry(project)
    thread = await a_work_thread(project)
    async with async_session() as session:
        stored = await session.get(Project, project.id)
        assert stored is not None
        stored.name = "renamed"
        await session.commit()

    resolved = await registry.of(thread)
    assert resolved is not None
    assert resolved.id == project.id
    assert resolved.name == "renamed"
    assert await registry.get("inky") is None
    renamed = await registry.get("renamed")
    assert renamed is not None
    assert renamed.id == resolved.id
    assert await registry.resolve(project.root) == "renamed"


async def test_an_unattributed_thread_is_in_no_project() -> None:
    # Every thread until one is declared for it, and every thread of a kind that
    # cannot carry one.
    assert await ProjectManager().of(await a_work_thread(None)) is None


async def test_a_thread_filed_under_a_disabled_project_is_in_none(
    tmp_path: Path,
) -> None:
    # Disabling a project preserves its thread attribution.
    root = directory(tmp_path / "inky")
    registry = await a_registry(a_project(root))
    thread = await a_work_thread(await registry.get("inky"))
    async with async_session() as session:
        project = await session.one(Project, expressions=[Project["name"] == "inky"])
        project.enabled = False
        await session.commit()

    assert await registry.of(thread) is None


async def test_a_threads_project_is_available_to_another_manager(
    tmp_path: Path,
) -> None:
    registry = await a_registry(a_project(directory(tmp_path / "inky")))
    thread = await a_work_thread(await registry.get("inky"))

    resolved = await ProjectManager().of(thread)
    assert resolved is not None
    assert resolved.id == thread.project_id


async def test_project_owner_is_required(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="owner_id"):
        Project.model_validate(
            {
                "root": str(tmp_path),
            }
        )


async def test_project_names_are_unique_within_the_owner(tmp_path: Path) -> None:
    other = await a_user("other-project-owner")
    first = a_project(tmp_path / "first", name="same")
    second = a_project(tmp_path / "second", name="same", owner_id=other.id)
    async with async_session() as session:
        session.add_all([first, second])
        await session.commit()
    async with async_session() as session:
        stored = await session.get(Project, second.id)
        assert stored is not None
        assert stored.owner_id == other.id
        assert stored.name == first.name
        session.add(a_project(tmp_path / "third", name="same"))
        with pytest.raises(IntegrityError, match="UNIQUE"):
            await session.commit()


async def test_project_owner_must_exist(tmp_path: Path) -> None:
    async with async_session() as session:
        session.add(a_project(tmp_path, owner_id=uuid7()))
        with pytest.raises(IntegrityError, match="FOREIGN KEY"):
            await session.commit()


@pytest.mark.parametrize(
    "payload",
    [
        {"kind": "project", "remote_url": "https://github.com/example/repo.git"},
        {"kind": "github"},
        {"kind": "unknown"},
        {"kind": "github", "remote_url": "/tmp/repo"},
        {"kind": "github", "remote_url": "https://gitlab.com/example/repo.git"},
        {"kind": "project", "upstream": {"kind": "directory", "path": "/tmp"}},
    ],
)
def test_project_variants_reject_incompatible_fields(
    tmp_path: Path, payload: dict[str, str | dict[str, str]]
) -> None:
    with pytest.raises(ValidationError):
        ProjectAdapter.validate_python(
            payload | {"owner_id": PROJECT_OWNER_ID, "root": tmp_path}
        )


@pytest.mark.parametrize("kind", ["project", "github"])
def test_project_variant_serialization_round_trips(tmp_path: Path, kind: str) -> None:
    payload = {"kind": kind}
    if kind == "github":
        payload["remote_url"] = "https://github.com/example/repo.git"
    project = ProjectAdapter.validate_python(
        payload | {"owner_id": PROJECT_OWNER_ID, "root": tmp_path}
    )
    restored = ProjectAdapter.validate_json(ProjectAdapter.dump_json(project))
    assert type(restored) is type(project)
    assert restored.model_dump() == project.model_dump()
