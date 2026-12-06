"""A thread row says which surface it is, and only work can carry a project.

`Thread.kind` records the surface when the row is created; new DMs and group chats
refuse project bindings. Continuing an existing thread ignores project arguments;
an explicit `ThreadManager.bind` still refuses ineligible surfaces.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate.managers import UserManager
from octomate.managers.files import FileManager
from octomate.nerve import Nerve
from octomate.schemas.project import Project
from octomate.schemas.thread import (
    Thread,
    ThreadKey,
)
from tests.support.managers import (
    PROJECT_OWNER_ID,
    a_project,
    a_registry,
    a_thread_manager,
)
from tests.support.users import a_user

SLACK_DM = ThreadKey(channel_tentacle_id="slack", chat_type="dm", chat_id="D1")
SLACK_CHANNEL = ThreadKey(channel_tentacle_id="slack", chat_type="group", chat_id="C1")
SLACK_THREAD = ThreadKey(
    channel_tentacle_id="slack",
    chat_type="thread",
    chat_id="C1",
    channel_thread_id="1710000000.000001",
)
LARK_SUB_THREAD = ThreadKey(
    channel_tentacle_id="lark",
    chat_type="thread",
    chat_id="oc_1",
    channel_thread_id="omt_sub_1",
)
CLAUDE_SESSION = ThreadKey(
    channel_tentacle_id="claude", chat_type="thread", chat_id="sess-1"
)
CODEX_SESSION = ThreadKey(
    channel_tentacle_id="codex", chat_type="thread", chat_id="sess-2"
)


@pytest.fixture(autouse=True)
async def _db(in_memory_engine: AsyncEngine) -> None:
    return


async def inky(tmp_path: Path) -> Project:
    """The one project a test attributes to. Its row has to be persisted:
    `threads.project_id` is a real foreign key."""
    root = tmp_path / "inky"
    root.mkdir(parents=True, exist_ok=True)
    manager = await a_registry(a_project(root))
    project = await manager.get(PROJECT_OWNER_ID, name="inky")
    assert project is not None
    return project


async def test_each_surface_is_recorded_as_what_it_is() -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    owner = await a_user("alice")

    kinds = [
        (
            await manager.ensure(
                key,
                native=key in {CLAUDE_SESSION, CODEX_SESSION},
                owner_id=owner.id if key.chat_type == "dm" else None,
            )
        ).kind
        for key in (
            SLACK_DM,
            SLACK_CHANNEL,
            SLACK_THREAD,
            LARK_SUB_THREAD,
            CLAUDE_SESSION,
            CODEX_SESSION,
        )
    ]

    assert kinds == [
        "dm",
        "group",
        "thread",
        "thread",
        "native_thread",
        "native_thread",
    ]


async def test_the_kind_is_on_the_row_a_later_reader_loads() -> None:
    """The point of the column: a later reader takes the kind off the row."""
    owner = await a_user("alice")
    await a_thread_manager(
        files=FileManager(), nerve=Nerve(), users=UserManager()
    ).ensure(SLACK_DM, owner_id=owner.id)

    reloaded = await a_thread_manager(
        files=FileManager(), nerve=Nerve(), users=UserManager()
    ).ensure(SLACK_DM)

    assert reloaded.kind == "dm"


async def test_native_kind_is_explicit_and_survives_address_only_lookup() -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    key = ThreadKey(
        channel_tentacle_id="coding", chat_type="thread", chat_id="uploaded-session"
    )
    tailed = await manager.ensure(key, native=True)
    reloaded = await manager.ensure(key)
    assert reloaded.id == tailed.id
    assert reloaded.kind == "native_thread"
    assert reloaded.channel_tentacle_id == "coding"
    ordinary = await manager.ensure(
        ThreadKey(
            channel_tentacle_id="codex", chat_type="thread", chat_id="ordinary-session"
        )
    )
    assert ordinary.kind == "thread"
    with pytest.raises(ValueError, match="cannot claim an ordinary thread"):
        await manager.ensure(ordinary.key, native=True)
    with pytest.raises(ValueError, match="requires a thread address"):
        await manager.ensure(
            ThreadKey(channel_tentacle_id="coding", chat_type="dm", chat_id="owner"),
            native=True,
        )


def test_a_row_that_contradicts_its_key_is_refused() -> None:
    """The key is the channel's fact and the row is our copy, so a copy that
    disagrees is corrupt rather than a second opinion."""
    with pytest.raises(ValidationError, match="calls itself a thread"):
        Thread(
            channel_tentacle_id="slack",
            chat_type="dm",
            chat_id="D1",
            kind="thread",
        )


def test_a_native_row_requires_a_thread_address() -> None:
    with pytest.raises(ValidationError, match="calls itself a native_thread"):
        Thread(
            channel_tentacle_id="claude",
            chat_type="dm",
            chat_id="sess-1",
            kind="native_thread",
        )


async def test_a_dm_is_refused_a_project(tmp_path: Path) -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    project = await inky(tmp_path)

    with pytest.raises(ValueError, match="is a dm and cannot be attributed"):
        await manager.ensure(SLACK_DM, project=project, owner_id=project.owner_id)

    # Refused, not dropped — and no row written behind the caller's back.
    assert await manager.get(SLACK_DM, with_messages=False) is None


async def test_a_group_chat_is_refused_a_project(tmp_path: Path) -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    project = await inky(tmp_path)

    with pytest.raises(ValueError, match="is a group and cannot be attributed"):
        await manager.ensure(SLACK_CHANNEL, project=project)


@pytest.mark.parametrize("key", [SLACK_DM, SLACK_CHANNEL])
@pytest.mark.parametrize("primary", [False, True])
async def test_existing_chat_ignores_unused_project_arguments(
    tmp_path: Path, key: ThreadKey, primary: bool
) -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    project = await inky(tmp_path)
    existing = await manager.ensure(key, owner_id=project.owner_id)

    continued = await manager.ensure(
        key,
        project=project if primary else None,
        additional_projects=[] if primary else [project],
    )

    assert continued.id == existing.id
    stored = await manager.get(existing.id, with_messages=False)
    assert stored is not None
    assert stored.project_id is None
    assert not await stored.additional_projects


async def test_a_slack_thread_and_a_lark_sub_thread_are_attributed(
    tmp_path: Path,
) -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    project = await inky(tmp_path)

    slack = await manager.ensure(
        SLACK_THREAD, project=project, owner_id=PROJECT_OWNER_ID
    )
    lark = await manager.ensure(
        LARK_SUB_THREAD, project=project, owner_id=PROJECT_OWNER_ID
    )

    assert [slack.project_id, lark.project_id] == [project.id, project.id]


async def test_a_native_thread_keeps_the_attribution_octo_31_gives_it(
    tmp_path: Path,
) -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    project = await inky(tmp_path)

    claude = await manager.ensure(
        CLAUDE_SESSION, project=project, native=True, owner_id=PROJECT_OWNER_ID
    )
    codex = await manager.ensure(
        CODEX_SESSION, project=project, native=True, owner_id=PROJECT_OWNER_ID
    )

    assert [claude.project_id, codex.project_id] == [project.id, project.id]


async def test_a_chat_thread_binds_to_the_project_it_had_none_of(
    tmp_path: Path,
) -> None:
    # The attribution a chat thread has no way to be given at creation,
    # arriving on the turn someone says what the thread is about.
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    project = await inky(tmp_path)
    thread = await manager.ensure(SLACK_THREAD, owner_id=PROJECT_OWNER_ID)
    assert thread.project_id is None

    bound = await manager.bind(thread.id, project)

    assert bound.project_id == project.id
    attributed = await bound.project
    assert attributed is not None
    assert attributed.name == "inky"
    # `ensure` re-reads the row, so every later turn in the thread runs with the
    # binding.
    assert (await manager.ensure(SLACK_THREAD)).project_id == project.id


async def test_a_dm_cannot_be_bound_either(tmp_path: Path) -> None:
    # `ensure` refuses a DM a project at creation; binding is the other door into
    # the same room, and a DM outlives every project in it either way.
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    project = await inky(tmp_path)
    dm = await manager.ensure(SLACK_DM, owner_id=project.owner_id)

    with pytest.raises(ValueError, match="is a dm and cannot be attributed"):
        await manager.bind(dm.id, project)


async def test_binding_a_thread_that_does_not_exist_is_refused(
    tmp_path: Path,
) -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    project = await inky(tmp_path)

    with pytest.raises(ValueError, match="no thread"):
        await manager.bind(uuid7(), project)
