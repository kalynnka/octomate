"""Persisted user projects and native working-directory resolution."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate.database import async_session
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

    assert await manager.resolve(PROJECT_OWNER_ID, tmp_path / "elsewhere") is None


async def test_pages_filter_before_limiting_and_keep_stable_order(
    tmp_path: Path,
) -> None:
    other = await a_user("other")
    projects = [a_project(tmp_path / f"project-{i}") for i in range(5)]
    await a_registry(
        *projects,
        a_project(tmp_path / "disabled", enabled=False),
        a_project(tmp_path / "foreign", owner_id=other.id),
    )
    manager = await a_registry()
    first = await manager.list(PROJECT_OWNER_ID, enabled=True, limit=2)
    assert [project.id for project in first] == [p.id for p in projects[:2]]
    assert first.total == 5
    assert first.has_more
    async with async_session() as session:
        saved = await session.get(Project, projects[0].id)
        assert saved is not None
        saved.name = "renamed"
        await session.commit()
    second = await manager.list(
        PROJECT_OWNER_ID, enabled=True, limit=2, cursor=first.next_cursor
    )
    last = await manager.list(
        PROJECT_OWNER_ID, enabled=True, limit=2, cursor=second.next_cursor
    )
    assert [project.id for project in (*first, *second, *last)] == [
        p.id for p in projects
    ]
    assert not last.has_more
    assert last.total == 5
    foreign = await manager.list(other.id, enabled=True, cursor=first.next_cursor)
    assert all(project.owner_id == other.id for project in foreign)
    disabled = await manager.list(PROJECT_OWNER_ID, enabled=False)
    assert [project.name for project in disabled] == ["disabled"]
    empty = await manager.list(PROJECT_OWNER_ID, cursor=last.next_cursor, enabled=True)
    assert not empty
    assert not empty.has_more


async def test_default_page_is_bounded_but_cwd_resolution_reads_all_roots(
    tmp_path: Path,
) -> None:
    projects = [a_project(tmp_path / f"project-{i}") for i in range(20)]
    nested = a_project(projects[0].root / "nested")
    manager = await a_registry(*projects, nested)
    first = await manager.list(PROJECT_OWNER_ID)
    assert len(first) == 20
    assert first.total == 21
    assert first.has_more
    last = await manager.list(PROJECT_OWNER_ID, cursor=first.next_cursor)
    assert [project.id for project in last] == [nested.id]
    assert not last.has_more
    resolved = await manager.resolve(PROJECT_OWNER_ID, nested.root / "src")
    assert resolved is not None
    assert resolved.id == nested.id


async def test_search_filters_names_and_descriptions_before_paging(
    tmp_path: Path,
) -> None:
    other = await a_user("search-owner")
    unrelated = [a_project(tmp_path / f"unrelated-{i}") for i in range(20)]
    matches = [
        a_project(tmp_path / "needle-first"),
        a_project(tmp_path / "described"),
        a_project(tmp_path / "needle-last"),
    ]
    matches[1].description = "Work on the Needle service"
    manager = await a_registry(
        *unrelated,
        *matches,
        a_project(tmp_path / "needle-disabled", enabled=False),
        a_project(tmp_path / "needle-private", owner_id=other.id),
    )
    first = await manager.list(
        PROJECT_OWNER_ID, query="  NEEDLE  ", enabled=True, limit=2
    )
    assert [project.id for project in first] == [p.id for p in matches[:2]]
    assert first.total == 3
    assert first.has_more
    last = await manager.list(
        PROJECT_OWNER_ID,
        query="needle",
        enabled=True,
        limit=2,
        cursor=first.next_cursor,
    )
    assert [project.id for project in last] == [matches[-1].id]
    assert last.total == 3
    assert not last.has_more
    empty = await manager.list(PROJECT_OWNER_ID, query="missing", enabled=True)
    assert not empty
    assert empty.total == 0
    assert not empty.has_more
    unfiltered = await manager.list(PROJECT_OWNER_ID, query="  ", enabled=True)
    assert len(unfiltered) == 20
    assert unfiltered.total == 23


@pytest.mark.parametrize("limit", [0, -1, 101])
async def test_project_pages_reject_invalid_limits(limit: int) -> None:
    manager = await a_registry()
    with pytest.raises(ValueError, match="between 1 and 100"):
        await manager.list(PROJECT_OWNER_ID, limit=limit)


async def test_project_pages_reject_invalid_cursors() -> None:
    manager = await a_registry()
    with pytest.raises(ValueError, match="cursor"):
        await manager.list(PROJECT_OWNER_ID, cursor="not-a-cursor")


async def test_a_cwd_under_a_registered_root_resolves_to_that_project(
    tmp_path: Path,
) -> None:
    root = directory(tmp_path / "inky")
    manager = await a_registry(a_project(root))

    resolved = await manager.resolve(PROJECT_OWNER_ID, root / "octomate" / "managers")
    assert resolved is not None
    assert resolved.name == "inky"


async def test_the_root_itself_resolves(tmp_path: Path) -> None:
    root = directory(tmp_path / "inky")
    manager = await a_registry(a_project(root))

    resolved = await manager.resolve(PROJECT_OWNER_ID, root)
    assert resolved is not None
    assert resolved.name == "inky"


async def test_resolving_registers_nothing(tmp_path: Path) -> None:
    # Sessions stopped registering projects, so resolution is a pure read —
    # a miss mints no project, and a hit does not duplicate one.
    project = a_project(directory(tmp_path / "inky"))
    manager = await a_registry(project)

    assert await manager.resolve(PROJECT_OWNER_ID, tmp_path / "elsewhere") is None
    resolved = await manager.resolve(PROJECT_OWNER_ID, tmp_path / "inky" / "src")
    assert resolved is not None
    assert resolved.name == "inky"

    assert {stored.id for stored in await manager.list(PROJECT_OWNER_ID)} == {
        project.id
    }
    assert await find_project("elsewhere") is None


async def test_nested_roots_resolve_to_the_deeper_project(tmp_path: Path) -> None:
    # A monorepo and a package inside it are both projects; the specific one wins.
    mono = directory(tmp_path / "octoverse")
    manager = await a_registry(a_project(mono), a_project(directory(mono / "inky")))

    resolved = await manager.resolve(PROJECT_OWNER_ID, mono / "inky" / "octomate")
    assert resolved is not None
    assert resolved.name == "inky"
    resolved = await manager.resolve(PROJECT_OWNER_ID, mono / "kraken")
    assert resolved is not None
    assert resolved.name == "octoverse"


async def test_a_cwd_under_an_extra_root_resolves(tmp_path: Path) -> None:
    manager = await a_registry(
        a_project(
            directory(tmp_path / "inky"),
            extra_roots=[directory(tmp_path / "vscode")],
        )
    )

    resolved = await manager.resolve(PROJECT_OWNER_ID, tmp_path / "vscode" / "User")
    assert resolved is not None
    assert resolved.name == "inky"


async def test_a_root_written_with_a_tilde_expands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # pydantic keeps `~/...` literal, so an unexpanded root would match nothing.
    monkeypatch.setenv("HOME", str(tmp_path))
    directory(tmp_path / "Projects" / "inky")
    manager = await a_registry(a_project(Path("~/Projects/inky")))

    resolved = await manager.resolve(
        PROJECT_OWNER_ID, tmp_path / "Projects" / "inky" / "octomate"
    )
    assert resolved is not None
    assert resolved.name == "inky"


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
        Project.model_validate({"owner_id": PROJECT_OWNER_ID, "root": "/"})


async def test_a_github_project_round_trips(tmp_path: Path) -> None:
    remote_url = "git@github.com:octoverse/inky.git"
    await a_registry(
        a_project(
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
    await a_registry(a_project(tmp_path / "inky"))

    stored = await find_project("inky")
    assert type(stored) is Project
    assert stored.kind == "project"
    assert stored.root == tmp_path / "inky"
    assert "remote_url" not in stored.model_dump()


def test_a_project_requires_a_canonical_volume(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="volume_id"):
        Project.model_validate({"owner_id": PROJECT_OWNER_ID, "root": tmp_path})


async def test_a_root_containing_a_space_is_stored_verbatim(tmp_path: Path) -> None:
    # It was percent-encoded while roots were urls; nothing encodes it now.
    root = directory(tmp_path / "Application Support" / "Code")
    project = a_project(root, name="vscode")
    manager = await a_registry(project)

    stored = await manager.get(PROJECT_OWNER_ID, name="vscode")
    assert stored is not None
    assert stored.root == root
    resolved = await manager.resolve(PROJECT_OWNER_ID, root / "User")
    assert resolved is not None
    assert resolved.name == "vscode"


async def test_a_symlinked_cwd_resolves_to_the_real_root(tmp_path: Path) -> None:
    # `is_relative_to` is lexical, so both sides have to be resolved first.
    root = tmp_path / "real"
    (root / "octomate").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(root)
    manager = await a_registry(a_project(root, name="inky"))

    resolved = await manager.resolve(PROJECT_OWNER_ID, link / "octomate")
    assert resolved is not None
    assert resolved.name == "inky"


async def test_a_symlinked_root_resolves(tmp_path: Path) -> None:
    real = tmp_path / "real"
    (real / "octomate").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(real)
    manager = await a_registry(a_project(link, name="inky"))

    resolved = await manager.resolve(PROJECT_OWNER_ID, real / "octomate")
    assert resolved is not None
    assert resolved.name == "inky"


async def test_a_root_reached_through_a_symlinked_tmp_resolves(tmp_path: Path) -> None:
    real = tmp_path / "private" / "tmp"
    real.mkdir(parents=True)
    link = tmp_path / "tmp"
    link.symlink_to(real, target_is_directory=True)
    manager = await a_registry(a_project(link, name="scratch"))

    resolved = await manager.resolve(PROJECT_OWNER_ID, link / "whatever")
    assert resolved is not None
    assert resolved.name == "scratch"
    resolved = await manager.resolve(PROJECT_OWNER_ID, real / "whatever")
    assert resolved is not None
    assert resolved.name == "scratch"


async def test_a_root_that_is_not_on_disk_still_resolves(tmp_path: Path) -> None:
    # A project outlives the directory it was found at, and the same type rehydrates
    # every row — so one deleted checkout must not stop the registry loading.
    manager = await a_registry(a_project(tmp_path / "deleted"))

    resolved = await manager.resolve(PROJECT_OWNER_ID, tmp_path / "deleted" / "src")
    assert resolved is not None
    assert resolved.name == "deleted"


async def test_a_new_manager_reads_every_row_without_preloading(tmp_path: Path) -> None:
    root = directory(tmp_path / "inky")
    project = a_project(root)
    await a_registry(project)

    fresh = await a_registry()

    assert {stored.id for stored in await fresh.list(PROJECT_OWNER_ID)} == {project.id}
    resolved = await fresh.resolve(PROJECT_OWNER_ID, root / "octomate")
    assert resolved is not None
    assert resolved.name == "inky"


async def test_get_and_list_read_the_database(tmp_path: Path) -> None:
    manager = await a_registry(
        a_project(directory(tmp_path / "inky")),
        a_project(directory(tmp_path / "kraken")),
    )

    inky = await manager.get(PROJECT_OWNER_ID, name="inky")
    assert inky is not None
    assert inky.root == tmp_path / "inky"
    assert {project.name for project in await manager.list(PROJECT_OWNER_ID)} == {
        "inky",
        "kraken",
    }


async def test_get_is_none_for_a_name_nothing_is_registered_as(tmp_path: Path) -> None:
    manager = await a_registry(a_project(directory(tmp_path / "inky")))

    assert await manager.get(PROJECT_OWNER_ID, name="kraken") is None


async def test_existing_managers_see_new_projects_without_reloading(
    tmp_path: Path,
) -> None:
    manager = await a_registry()
    assert await manager.get(PROJECT_OWNER_ID, name="inky") is None
    assert not await manager.list(PROJECT_OWNER_ID)
    assert await manager.resolve(PROJECT_OWNER_ID, tmp_path / "inky") is None

    project = a_project(tmp_path / "inky")
    await a_registry(project)

    stored = await manager.get(PROJECT_OWNER_ID, name="inky")
    assert stored is not None
    assert stored.id == project.id
    assert {stored.id for stored in await manager.list(PROJECT_OWNER_ID)} == {
        project.id
    }
    resolved = await manager.resolve(PROJECT_OWNER_ID, project.root)
    assert resolved is not None
    assert resolved.name == "inky"


async def test_same_named_projects_remain_distinct(tmp_path: Path) -> None:
    other = await a_user("other-project-owner")
    first = a_project(tmp_path / "first", name="same")
    second = a_project(tmp_path / "second", name="same", owner_id=other.id)
    manager = await a_registry(first, second)

    assert {project.id for project in await manager.list(PROJECT_OWNER_ID)} == {
        first.id
    }
    assert {project.id for project in await manager.list(other.id)} == {second.id}
    resolved = await manager.resolve(PROJECT_OWNER_ID, first.root)
    assert resolved is not None
    assert resolved.name == first.name
    resolved = await manager.resolve(other.id, second.root)
    assert resolved is not None
    assert resolved.name == second.name
    first_named = await manager.get(first.owner_id, name="same")
    second_named = await manager.get(second.owner_id, name="same")
    assert first_named is not None
    assert second_named is not None
    assert first_named.id == first.id
    assert second_named.id == second.id


@pytest.mark.parametrize("name", ["", "   "])
def test_project_requires_a_nonblank_name(tmp_path: Path, name: str) -> None:
    with pytest.raises(ValidationError, match="name"):
        a_project(tmp_path / "kraken", name=name)


def test_project_requires_an_explicit_name(tmp_path: Path) -> None:
    project = a_project(tmp_path / "kraken")
    with pytest.raises(ValidationError, match="name"):
        Project.model_validate(project.model_dump(exclude={"name"}))


async def test_project_reads_hide_another_owners_projects(tmp_path: Path) -> None:
    other = await a_user("other-project-owner")
    project = a_project(tmp_path / "private")
    manager = await a_registry(project)

    owned = await manager.get(project.owner_id, project_id=project.id)
    assert owned is not None
    assert owned.id == project.id
    assert await manager.get(other.id, project_id=project.id) is None
    assert await manager.get(other.id, project_id=uuid7()) is None
    assert await manager.get(other.id, name=project.name) is None
    assert not await manager.list(other.id)
    assert await manager.resolve(other.id, project.root / "src") is None
    with pytest.raises(FileNotFoundError, match="Project not found"):
        await manager.get(other.id, thread=await a_work_thread(project))


async def test_foreign_nested_root_does_not_hide_the_owners_project(
    tmp_path: Path,
) -> None:
    other = await a_user("other-project-owner")
    project = a_project(tmp_path / "parent")
    nested = a_project(project.root / "nested", owner_id=other.id)
    manager = await a_registry(project, nested)

    resolved = await manager.resolve(project.owner_id, nested.root / "src")
    assert resolved is not None
    assert resolved.id == project.id
    other_resolved = await manager.resolve(other.id, nested.root / "src")
    assert other_resolved is not None
    assert other_resolved.id == nested.id


async def test_an_empty_registry_resolves_nothing(tmp_path: Path) -> None:
    manager = await a_registry()

    assert await manager.resolve(PROJECT_OWNER_ID, tmp_path) is None
    assert not await manager.list(PROJECT_OWNER_ID)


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
        owner_id=project.owner_id if project else None,
    )


async def test_project_lookup_combines_filters(tmp_path: Path) -> None:
    project = a_project(tmp_path / "inky")
    other = a_project(tmp_path / "kraken")
    manager = await a_registry(project, other)

    found = await manager.get(
        project.owner_id, project_id=project.id, name=project.name
    )
    assert found is not None
    assert found.id == project.id
    assert (
        await manager.get(project.owner_id, project_id=project.id, name=other.name)
        is None
    )


async def test_project_lookup_requires_a_filter() -> None:
    manager = await a_registry()
    with pytest.raises(ValueError, match="requires an ID, name, or thread"):
        await manager.get(PROJECT_OWNER_ID)


async def test_a_threads_project_is_the_registered_one(tmp_path: Path) -> None:
    registry = await a_registry(a_project(directory(tmp_path / "inky")))
    thread = await a_work_thread(await registry.get(PROJECT_OWNER_ID, name="inky"))

    resolved = await registry.get(PROJECT_OWNER_ID, thread=thread)
    assert resolved is not None
    assert resolved.id == thread.project_id


async def test_threads_keep_their_same_named_projects(tmp_path: Path) -> None:
    other = await a_user("other-project-owner")
    first = a_project(tmp_path / "first", name="same")
    second = a_project(tmp_path / "second", name="same", owner_id=other.id)
    registry = await a_registry(first, second)
    first_thread = await a_work_thread(first)
    second_thread = await a_work_thread(second)

    first_resolved = await registry.get(PROJECT_OWNER_ID, thread=first_thread)
    second_resolved = await registry.get(other.id, thread=second_thread)
    assert first_resolved is not None
    assert second_resolved is not None
    assert first_resolved.id == first.id
    assert second_resolved.id == second.id

    async with async_session() as session:
        stored = await session.get(Project, first.id)
        assert stored is not None
        stored.enabled = False
        await session.commit()

    assert await registry.get(PROJECT_OWNER_ID, thread=first_thread) is None
    remaining = await registry.get(other.id, thread=second_thread)
    assert remaining is not None
    assert remaining.id == second.id
    assert await registry.resolve(PROJECT_OWNER_ID, first.root) is None
    resolved = await registry.resolve(other.id, second.root)
    assert resolved is not None
    assert resolved.name == second.name


async def test_renaming_a_project_preserves_thread_resolution(tmp_path: Path) -> None:
    project = a_project(tmp_path / "inky")
    registry = await a_registry(project)
    thread = await a_work_thread(project)
    async with async_session() as session:
        stored = await session.get(Project, project.id)
        assert stored is not None
        stored.name = "renamed"
        await session.commit()

    resolved = await registry.get(PROJECT_OWNER_ID, thread=thread)
    assert resolved is not None
    assert resolved.id == project.id
    assert resolved.name == "renamed"
    assert await registry.get(PROJECT_OWNER_ID, name="inky") is None
    renamed = await registry.get(PROJECT_OWNER_ID, name="renamed")
    assert renamed is not None
    assert renamed.id == resolved.id
    resolved = await registry.resolve(PROJECT_OWNER_ID, project.root)
    assert resolved is not None
    assert resolved.name == "renamed"


async def test_an_unattributed_thread_is_in_no_project() -> None:
    # Every thread until one is declared for it, and every thread of a kind that
    # cannot carry one.
    manager = await a_registry()
    assert await manager.get(PROJECT_OWNER_ID, thread=await a_work_thread(None)) is None


async def test_a_thread_filed_under_a_disabled_project_is_in_none(
    tmp_path: Path,
) -> None:
    # Disabling a project preserves its thread attribution.
    root = directory(tmp_path / "inky")
    registry = await a_registry(a_project(root))
    thread = await a_work_thread(await registry.get(PROJECT_OWNER_ID, name="inky"))
    async with async_session() as session:
        project = await session.one(Project, expressions=[Project["name"] == "inky"])
        project.enabled = False
        await session.commit()

    assert await registry.get(PROJECT_OWNER_ID, thread=thread) is None


async def test_a_threads_project_is_available_to_another_manager(
    tmp_path: Path,
) -> None:
    registry = await a_registry(a_project(directory(tmp_path / "inky")))
    thread = await a_work_thread(await registry.get(PROJECT_OWNER_ID, name="inky"))

    fresh = await a_registry()
    resolved = await fresh.get(PROJECT_OWNER_ID, thread=thread)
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
            payload | a_project(tmp_path).model_dump(exclude={"kind"})
        )


@pytest.mark.parametrize("kind", ["project", "github"])
def test_project_variant_serialization_round_trips(tmp_path: Path, kind: str) -> None:
    payload = {"kind": kind}
    if kind == "github":
        payload["remote_url"] = "https://github.com/example/repo.git"
    project = ProjectAdapter.validate_python(
        payload | a_project(tmp_path).model_dump(exclude={"kind"})
    )
    restored = ProjectAdapter.validate_json(ProjectAdapter.dump_json(project))
    assert type(restored) is type(project)
    assert restored.model_dump() == project.model_dump()
