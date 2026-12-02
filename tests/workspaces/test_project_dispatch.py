"""A thread's project decides where both agents run.

The thread is the only place a project is declared: every conversation belongs to
one, so a run asks its thread rather than carrying a copy. With nothing declared, a
run still gets a workspace — a fork of the empty repository, thrown away when the
run ends — so the directory is never Octomate's own.

Where a declared thread lands is not the project's root — the
person's own checkout, shared by everyone — but this thread's fork of it, at
`.octomate/workspaces/<thread_id>`. The project still decides which fork.

And what the turn did there does not stay there: the turn-end save leaves it on the
thread's ref in the mirror, so the fork is a cache rather than the only copy.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
from pathlib import Path

import pytest
from claude_agent_sdk import ClaudeAgentOptions
from openai_codex.api import Sandbox
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import OctomateConfig
from octomate.config.agents import ClaudeCodeConfig, CodexConfig
from octomate.config.workspaces import WorkspacesConfig
from octomate.database import async_session
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.thread import Thread, ThreadKey
from octomate.schemas.user import User
from octomate.schemas.volumes.git import run_git
from octomate.tentacles.claude import ClaudeTentacle
from octomate.tentacles.claude import ink as claude_ink
from octomate.tentacles.codex import CodexTentacle
from octomate.tentacles.codex import pool as codex_pool
from tests.agent.codex.test_tentacle import (
    FakeCodex,
    reset_fake_codex,
    text_script,
)
from tests.agent.codex.test_tentacle import (
    native_thread_handles as native_thread_handles,
)
from tests.support.agents import RecordingClaudeClient
from tests.support.invocations import invocation_for, volume_for
from tests.support.managers import (
    FakeConversationManager,
    a_project,
    a_registry,
)

KEY = ChannelAddress(
    channel_tentacle_id="im", chat_type="dm", chat_id="alice", user_id="alice"
)


OWNER_ID = uuid7()


@pytest.fixture(autouse=True)
async def _db(in_memory_engine: AsyncEngine) -> None:
    async with async_session() as session:
        session.add(User(id=OWNER_ID, username="workspace-owner"))
        await session.commit()


def repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


async def a_thread(octomate: Octomate, chat_id: str, project: str = "") -> Thread:
    """A persisted thread, optionally in a declared project — both its thread row and
    the project it references have to exist, since each is a real foreign key. A
    platform thread, since only work carries a project."""
    return await octomate.threads.ensure(
        ThreadKey(
            channel_tentacle_id="im",
            chat_type="thread",
            chat_id=chat_id,
            channel_thread_id="t1",
        ),
        project=await octomate.projects.get(OWNER_ID, name=project)
        if project
        else None,
        owner_id=OWNER_ID,
    )


def a_claude(octomate: Octomate) -> ClaudeTentacle:
    return ClaudeTentacle(
        octomate,
        auth=octomate.auth,
        habitats=octomate.habitats["native"],
        config=ClaudeCodeConfig(),
        commands=octomate.commands,
        projects=octomate.projects,
        threads=octomate.threads,
        files=octomate.files,
        conversations=octomate.conversations,
        deferred_actions=octomate.deferred_actions,
        workspaces=octomate.workspaces,
        users=octomate.users,
        bearers=octomate.bearers,
        mcp=octomate.mcp,
    )


async def claude_run(octomate: Octomate, thread: Thread) -> ClaudeAgentOptions:
    """Drive one Claude run and answer with the options it handed the SDK."""
    tentacle = a_claude(octomate)
    async with (
        invocation_for(
            tentacle, conversation_address=KEY, thread_id=thread.id, owner_id=OWNER_ID
        ) as invocation,
        tentacle.run_stream_events(
            "do it", conversation_address=KEY, invocation=invocation, run_name="react"
        ) as stream,
    ):
        async for _event in stream:
            pass
    options = RecordingClaudeClient.last_options
    assert options is not None
    return options


async def codex_run(octomate: Octomate, thread: Thread) -> str | None:
    """Drive one Codex run and answer with the cwd its thread was started in."""
    tentacle = CodexTentacle(
        octomate,
        habitats=octomate.habitats["native"],
        config=CodexConfig(permission_mode="auto_review"),
        commands=octomate.commands,
        projects=octomate.projects,
        threads=octomate.threads,
        files=octomate.files,
        conversations=octomate.conversations,
        deferred_actions=octomate.deferred_actions,
        workspaces=octomate.workspaces,
        users=octomate.users,
        bearers=octomate.bearers,
        auth=octomate.auth,
        gateway_manager=octomate.gateway,
    )
    async with (
        tentacle,
        invocation_for(
            tentacle, conversation_address=KEY, thread_id=thread.id, owner_id=OWNER_ID
        ) as invocation,
        tentacle.run_stream_events(
            "do it", conversation_address=KEY, invocation=invocation, run_name="react"
        ) as stream,
    ):
        async for _event in stream:
            pass
    return FakeCodex.thread_calls[-1].cwd


@pytest.fixture(autouse=True)
def _fakes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", RecordingClaudeClient)
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done"))


def test_a_host_shares_its_registry_and_mirrors_with_its_workspaces() -> None:
    # The default is for a host nobody composed one for. It has to be built around
    # this host's own managers: a second registry would resolve no thread to a
    # project, and a second mirror manager would keep its own sync locks.
    octomate = Octomate(conversations=FakeConversationManager())

    assert octomate.workspaces.projects is octomate.projects
    assert octomate.workspaces.mirrors is octomate.mirrors
    assert octomate.mirrors.volumes is octomate.volumes
    assert octomate.workspaces.host_storage is octomate.volumes.host_storage


def test_the_host_initializes_workspaces_from_its_config() -> None:
    config = OctomateConfig(
        workspaces=WorkspacesConfig(idle_window=60.0, sweep_interval=30.0)
    )
    octomate = Octomate(conversations=FakeConversationManager(), config=config)
    assert octomate.workspaces.config is config.workspaces
    assert octomate.workspaces.config.idle_window == 60.0
    assert octomate.mirrors.config is config.mirrors
    assert octomate.mirrors.volumes is octomate.volumes


async def test_with_nothing_declared_claude_runs_in_a_workspace_of_its_own() -> None:
    # Never Octomate's own directory, which is where a run with nothing
    # set lands — on a server, the one holding the database and the config secrets.
    # A fork of the empty repository instead, which this run may write in.
    octomate = Octomate(conversations=FakeConversationManager())
    thread = await a_thread(octomate, "chat")

    options = await claude_run(octomate, thread)

    workspace = await octomate.workspaces.resolve(thread.id, None, OWNER_ID)
    home = workspace.home
    assert home is not None
    assert options.cwd == str(workspace.path)
    assert options.add_dirs == [str(home.path / ".claude/memory")]


async def test_with_nothing_declared_codex_runs_in_a_workspace_of_its_own() -> None:
    octomate = Octomate(conversations=FakeConversationManager())
    thread = await a_thread(octomate, "chat")

    cwd = await codex_run(octomate, thread)

    assert cwd == str(
        (await octomate.workspaces.resolve(thread.id, None, OWNER_ID)).path
    )


async def test_the_workspace_a_chat_run_had_is_gone_when_it_finishes() -> None:
    # The other half of forking one per run: nothing survives the turn, so the
    # empty tree stays empty and a conversation cannot accumulate a mess nobody
    # asked for.
    octomate = Octomate(conversations=FakeConversationManager())
    thread = await a_thread(octomate, "chat")

    options = await claude_run(octomate, thread)

    assert options.cwd is not None
    assert not await asyncio.to_thread(Path(options.cwd).exists)


async def test_the_workspace_a_codex_chat_run_had_is_gone_when_it_finishes() -> None:
    # Codex enters its workspace around the pooled client rather than around a
    # subprocess, so the ending is worth its own proof.
    octomate = Octomate(conversations=FakeConversationManager())
    thread = await a_thread(octomate, "chat")

    cwd = await codex_run(octomate, thread)

    assert cwd is not None
    assert not await asyncio.to_thread(Path(cwd).exists)


async def test_no_two_threads_in_no_project_share_a_directory() -> None:
    # What made one shared directory safe was that nothing could write in it. A
    # fork each is what lets a chat run write at all, and keeps two conversations
    # out of each other's files.
    octomate = Octomate(conversations=FakeConversationManager())
    first = await a_thread(octomate, "first")
    second = await a_thread(octomate, "second")

    one = (await claude_run(octomate, first)).cwd
    other = (await claude_run(octomate, second)).cwd

    assert one == str(
        (await octomate.workspaces.resolve(first.id, None, OWNER_ID)).path
    )
    assert other == str(
        (await octomate.workspaces.resolve(second.id, None, OWNER_ID)).path
    )


async def test_codex_scopes_writes_to_the_workspace_in_every_thread(
    tmp_path: Path,
) -> None:
    # The directory is the whole of Codex's boundary, and every run now has one of
    # its own to be scoped to — so the chat exception that made a shared directory
    # safe has nothing left to protect.
    octomate = Octomate(conversations=FakeConversationManager())
    octomate.workspaces.projects = await a_registry(
        a_project(repo(tmp_path / "inky"), owner_id=OWNER_ID)
    )

    await codex_run(octomate, await a_thread(octomate, "chat"))
    assert FakeCodex.thread_calls[-1].sandbox == Sandbox.workspace_write

    await codex_run(octomate, await a_thread(octomate, "work", "inky"))
    assert FakeCodex.thread_calls[-1].sandbox == Sandbox.workspace_write


async def test_a_thread_in_a_project_runs_claude_in_its_workspace(
    tmp_path: Path,
) -> None:
    inky = repo(tmp_path / "inky")
    (inky / "readme.md").write_text("hello")
    octomate = Octomate(conversations=FakeConversationManager())
    octomate.workspaces.projects = await a_registry(a_project(inky, owner_id=OWNER_ID))
    thread = await a_thread(octomate, "chat", "inky")

    options = await claude_run(octomate, thread)

    workspace = (await volume_for(octomate.workspaces, thread.id, OWNER_ID)).path
    assert options.cwd == str(workspace)
    # A fork of the project, not an empty directory named after the thread.
    assert (workspace / "readme.md").read_text() == "hello"


async def test_a_thread_in_a_project_runs_codex_in_its_workspace(
    tmp_path: Path,
) -> None:
    inky = repo(tmp_path / "inky")
    octomate = Octomate(conversations=FakeConversationManager())
    octomate.workspaces.projects = await a_registry(a_project(inky, owner_id=OWNER_ID))

    thread = await a_thread(octomate, "chat", "inky")

    assert await codex_run(octomate, thread) == str(
        (await volume_for(octomate.workspaces, thread.id, OWNER_ID)).path
    )


async def test_two_threads_on_one_project_never_share_a_directory(
    tmp_path: Path,
) -> None:
    # The failure this change exists to stop: two colleagues asking at once were two
    # agents in one checkout, where one run's uncommitted work is the other's to lose.
    inky = repo(tmp_path / "inky")
    octomate = Octomate(conversations=FakeConversationManager())
    octomate.workspaces.projects = await a_registry(a_project(inky, owner_id=OWNER_ID))
    one = await a_thread(octomate, "first", "inky")
    other = await a_thread(octomate, "second", "inky")

    first = (await claude_run(octomate, one)).cwd
    second = (await claude_run(octomate, other)).cwd

    assert first is not None
    assert second is not None
    assert first != second
    (Path(first) / "wip.py").write_text("mine")
    assert not (Path(second) / "wip.py").exists()
    # And neither of them is the checkout a person works in.
    assert not (inky / "wip.py").exists()


async def test_a_project_extra_root_is_reachable(tmp_path: Path) -> None:
    inky, settings = repo(tmp_path / "inky"), repo(tmp_path / "settings")
    octomate = Octomate(conversations=FakeConversationManager())
    octomate.workspaces.projects = await a_registry(
        a_project(inky, extra_roots=[settings], owner_id=OWNER_ID)
    )

    thread = await a_thread(octomate, "chat", "inky")
    options = await claude_run(octomate, thread)
    workspace = await octomate.workspaces.resolve(
        thread.id, await octomate.projects.get(OWNER_ID, thread=thread), OWNER_ID
    )
    home = workspace.home
    assert home is not None

    assert options.add_dirs == [
        str(settings),
        str(home.path / ".claude/memory"),
    ]


async def test_a_second_run_in_the_same_conversation_stays_in_the_workspace(
    tmp_path: Path,
) -> None:
    # Resuming resolves the same way as starting: the project belongs to the thread,
    # so a conversation that already exists is not a path around it — and the second
    # turn lands in the tree the first one left, work in progress included.
    inky = repo(tmp_path / "inky")
    octomate = Octomate(conversations=FakeConversationManager())
    octomate.workspaces.projects = await a_registry(a_project(inky, owner_id=OWNER_ID))
    thread = await a_thread(octomate, "chat", "inky")

    first = await claude_run(octomate, thread)
    assert first.cwd is not None
    (Path(first.cwd) / "wip.py").write_text("half done")
    options = await claude_run(octomate, thread)

    assert options.cwd == first.cwd
    assert (Path(first.cwd) / "wip.py").read_text() == "half done"


async def test_resuming_a_thread_syncs_nothing_and_forks_nothing(
    tmp_path: Path,
) -> None:
    # A workspace is not re-made from its mirror once it exists, so a later turn
    # pays for neither the fork nor the sync in front of it — which is also what
    # keeps a thread going while its upstream is unreachable.
    inky = repo(tmp_path / "inky")
    (inky / "readme.md").write_text("hello")
    octomate = Octomate(conversations=FakeConversationManager())
    octomate.workspaces.projects = await a_registry(a_project(inky, owner_id=OWNER_ID))
    thread = await a_thread(octomate, "chat", "inky")
    await claude_run(octomate, thread)

    (inky / "late.md").write_text("after the first turn")
    await claude_run(octomate, thread)

    project = await octomate.projects.get(OWNER_ID, name="inky")
    assert project is not None
    assert not (octomate.mirrors.path(project) / "late.md").exists()


async def test_a_thread_naming_an_undeclared_project_falls_back(
    tmp_path: Path,
) -> None:
    octomate = Octomate(conversations=FakeConversationManager())
    octomate.workspaces.projects = await a_registry(
        a_project(repo(tmp_path / "inky"), owner_id=OWNER_ID)
    )

    # A thread's project is a reference into the registry; a name the registry does
    # not carry has no root to run in, so the thread is a chat thread.
    thread = await a_thread(octomate, "chat", "retired")

    options = await claude_run(octomate, thread)

    assert options.cwd == str(
        (await octomate.workspaces.resolve(thread.id, None, OWNER_ID)).path
    )


async def a_project_thread(tmp_path: Path) -> tuple[Octomate, Thread, Path]:
    """An Octomate with one declared project, and a thread in it."""
    inky = repo(tmp_path / "inky")
    (inky / "readme.md").write_text("hello")
    octomate = Octomate(conversations=FakeConversationManager())
    octomate.workspaces.projects = await a_registry(a_project(inky, owner_id=OWNER_ID))
    return octomate, await a_thread(octomate, "chat", "inky"), inky


async def mirror_of(octomate: Octomate, name: str) -> Path:
    project = await octomate.projects.get(OWNER_ID, name=name)
    assert project is not None
    return octomate.mirrors.path(project)


async def test_a_turn_stamps_its_workspace_as_in_use(tmp_path: Path) -> None:
    # Idleness is measured from the turn that last asked for the workspace, and a
    # turn asks for it here. Nothing else stamps it: a run that edits a file two
    # directories down never touches the directory the sweep looks at, and a fork
    # inherits its date from the mirror.
    octomate, thread, _inky = await a_project_thread(tmp_path)
    await claude_run(octomate, thread)
    await octomate.workspaces.save(thread, OWNER_ID)
    workspace = (await volume_for(octomate.workspaces, thread.id, OWNER_ID)).path
    long_ago = time.time() - 30 * 24 * 60 * 60
    os.utime(workspace, (long_ago, long_ago))

    await claude_run(octomate, thread)

    assert await octomate.workspaces.prune(idle=3600.0) == []
    assert workspace.is_dir()


async def test_a_finished_turn_leaves_its_work_on_the_threads_ref(
    tmp_path: Path,
) -> None:
    octomate, thread, _inky = await a_project_thread(tmp_path)
    options = await claude_run(octomate, thread)
    assert options.cwd is not None
    (Path(options.cwd) / "work.md").write_text("done")

    await octomate.workspaces.save(thread, OWNER_ID)

    mirror = await mirror_of(octomate, "inky")
    ref = (await volume_for(octomate.workspaces, thread.id, OWNER_ID)).snapshot_ref
    assert await run_git("show", f"{ref}:work.md", cwd=mirror) == "done"


async def test_a_thread_pruned_between_turns_picks_up_where_it_left_off(
    tmp_path: Path,
) -> None:
    # The lifecycle end to end, through the path a real turn takes: the first turn forks
    # and leaves work, the sweep reclaims the disk, and the next turn finds the
    # same directory with the same tree in it. What a person sees is a thread that
    # carried on; what the disk saw in between is nothing at all.
    octomate, thread, _inky = await a_project_thread(tmp_path)
    first = await claude_run(octomate, thread)
    assert first.cwd is not None
    (Path(first.cwd) / "wip.py").write_text("half done")
    await run_git("checkout", "-b", "feat/theirs", cwd=Path(first.cwd))
    await octomate.workspaces.save(thread, OWNER_ID)

    assert await octomate.workspaces.prune(idle=0.0) == [
        (await volume_for(octomate.workspaces, thread.id, OWNER_ID)).id
    ]
    assert not await asyncio.to_thread(Path(first.cwd).exists)

    second = await claude_run(octomate, thread)

    assert second.cwd == first.cwd
    assert (Path(first.cwd) / "wip.py").read_text() == "half done"
    branch = await run_git("rev-parse", "--abbrev-ref", "HEAD", cwd=Path(first.cwd))
    assert branch.strip() == "feat/theirs"
    # And the conversation carried on rather than starting over: it is the
    # thread's, kept in the ledger, and losing the directory never touched it.
    conversations = octomate.conversations
    assert isinstance(conversations, FakeConversationManager)
    assert len(conversations.store) == 1


async def test_a_thread_in_no_project_has_no_work_to_leave(tmp_path: Path) -> None:
    # No project is no workspace, and nowhere to push it to either.
    octomate = Octomate(conversations=FakeConversationManager())
    octomate.workspaces.projects = await a_registry(
        a_project(repo(tmp_path / "inky"), owner_id=OWNER_ID)
    )
    thread = await a_thread(octomate, "chat")

    await octomate.workspaces.save(thread, OWNER_ID)

    assert not (tmp_path / ".octomate" / "mirrors").exists()


async def test_a_turn_whose_work_cannot_be_saved_says_so_and_carries_on(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # The turn already happened and already answered. Failing it now would report a
    # delivered answer as an error, so the loss of the backup is reported instead.
    octomate, thread, _inky = await a_project_thread(tmp_path)
    await claude_run(octomate, thread)
    shutil.rmtree(await mirror_of(octomate, "inky"))
    volume = await volume_for(octomate.workspaces, thread.id, OWNER_ID)
    (volume.path / "new-work.txt").write_text("unsaved")

    with caplog.at_level(logging.ERROR):
        await octomate.workspaces.save(thread, OWNER_ID)

    assert "could not be saved" in caplog.text
    assert (
        str((await volume_for(octomate.workspaces, thread.id, OWNER_ID)).path)
        in caplog.text
    )


async def test_claude_and_codex_receive_every_selected_checkout(tmp_path: Path) -> None:
    projects = [
        a_project(repo(tmp_path / name), owner_id=OWNER_ID)
        for name in ("primary", "additional")
    ]
    octomate = Octomate(conversations=FakeConversationManager())
    octomate.workspaces.projects = await a_registry(*projects)
    thread = await octomate.threads.ensure(
        ThreadKey(
            channel_tentacle_id="im",
            chat_type="thread",
            chat_id="multi",
            channel_thread_id="t1",
        ),
        project=projects[0],
        additional_projects=projects[1:],
        owner_id=OWNER_ID,
    )
    options = await claude_run(octomate, thread)
    workspace = await octomate.workspaces.resolve(
        thread.id, projects[0], OWNER_ID, additional_projects=projects[1:]
    )
    additional = str(workspace.additional_checkouts[0].path)
    assert options.cwd == str(workspace.path)
    assert workspace.home is not None
    assert options.add_dirs == [
        additional,
        str(workspace.home.path / ".claude/memory"),
    ]
    assert await codex_run(octomate, thread) == str(workspace.path)
    call = FakeCodex.thread_calls[-1]
    assert call.config is not None
    assert call.config["permissions"] == {
        "octomate-workspace": {
            "filesystem": {
                ":minimal": "read",
                ":workspace_roots": {".": "write"},
                additional: "write",
            }
        }
    }
    assert additional in (call.developer_instructions or "")
