"""Agents use persistent project volumes or temporary projectless directories."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from claude_agent_sdk import ClaudeAgentOptions
from openai_codex.api import Sandbox
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config.agents import ClaudeCodeConfig, CodexConfig
from octomate.database import async_session
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.thread import Thread, ThreadKey
from octomate.schemas.user import User
from tentacles.claude import ClaudeTentacle
from tentacles.claude import ink as claude_ink
from tentacles.codex import CodexTentacle
from tentacles.codex import pool as codex_pool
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
    host_with_conversations,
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


def test_a_host_shares_its_registry_and_volumes_with_its_workspaces() -> None:
    # The default is for a host nobody composed one for. It has to be built around
    # this host's own managers: a second registry would resolve no thread to a
    # project.
    octomate = Octomate()

    assert octomate.conversations.files is octomate.files
    assert octomate.workspaces.projects is octomate.projects
    assert octomate.workspaces.host_storage is octomate.volumes.host_storage


async def test_with_nothing_declared_claude_runs_in_a_workspace_of_its_own() -> None:
    # Never Octomate's own directory, which is where a run with nothing
    # set lands — on a server, the one holding the database and the config secrets.
    # A fork of the empty repository instead, which this run may write in.
    octomate = host_with_conversations(conversations=FakeConversationManager())
    thread = await a_thread(octomate, "chat")

    options = await claude_run(octomate, thread)

    workspace = await octomate.workspaces.resolve(thread.id, None, OWNER_ID)
    home = workspace.home
    assert home is not None
    assert options.cwd == str(workspace.path)
    assert workspace.environments is not None
    assert workspace.attachments is not None
    assert options.add_dirs == [
        str(workspace.environments.path),
        str(workspace.attachments.path / str(thread.id)),
        str(home.path / ".claude/memory"),
    ]


async def test_with_nothing_declared_codex_runs_in_a_workspace_of_its_own() -> None:
    octomate = host_with_conversations(conversations=FakeConversationManager())
    thread = await a_thread(octomate, "chat")

    cwd = await codex_run(octomate, thread)

    assert cwd == str(
        (await octomate.workspaces.resolve(thread.id, None, OWNER_ID)).path
    )


async def test_the_workspace_a_chat_run_had_is_gone_when_it_finishes() -> None:
    # The other half of forking one per run: nothing survives the turn, so the
    # empty tree stays empty and a conversation cannot accumulate a mess nobody
    # asked for.
    octomate = host_with_conversations(conversations=FakeConversationManager())
    thread = await a_thread(octomate, "chat")

    options = await claude_run(octomate, thread)

    assert options.cwd is not None
    assert not await asyncio.to_thread(Path(options.cwd).exists)


async def test_the_workspace_a_codex_chat_run_had_is_gone_when_it_finishes() -> None:
    # Codex enters its workspace around the pooled client rather than around a
    # subprocess, so the ending is worth its own proof.
    octomate = host_with_conversations(conversations=FakeConversationManager())
    thread = await a_thread(octomate, "chat")

    cwd = await codex_run(octomate, thread)

    assert cwd is not None
    assert not await asyncio.to_thread(Path(cwd).exists)


async def test_no_two_threads_in_no_project_share_a_directory() -> None:
    # What made one shared directory safe was that nothing could write in it. A
    # fork each is what lets a chat run write at all, and keeps two conversations
    # out of each other's files.
    octomate = host_with_conversations(conversations=FakeConversationManager())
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
    octomate = host_with_conversations(conversations=FakeConversationManager())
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
    octomate = host_with_conversations(conversations=FakeConversationManager())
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
    octomate = host_with_conversations(conversations=FakeConversationManager())
    octomate.workspaces.projects = await a_registry(a_project(inky, owner_id=OWNER_ID))

    thread = await a_thread(octomate, "chat", "inky")

    assert await codex_run(octomate, thread) == str(
        (await volume_for(octomate.workspaces, thread.id, OWNER_ID)).path
    )


async def test_two_threads_on_one_project_share_its_volume(
    tmp_path: Path,
) -> None:
    inky = repo(tmp_path / "inky")
    octomate = host_with_conversations(conversations=FakeConversationManager())
    octomate.workspaces.projects = await a_registry(a_project(inky, owner_id=OWNER_ID))
    one = await a_thread(octomate, "first", "inky")
    other = await a_thread(octomate, "second", "inky")

    first = (await claude_run(octomate, one)).cwd
    second = (await claude_run(octomate, other)).cwd

    assert first is not None
    assert second is not None
    assert first == second
    (Path(first) / "wip.py").write_text("mine")
    assert (Path(second) / "wip.py").read_text() == "mine"
    assert (inky / "wip.py").read_text() == "mine"


async def test_a_second_run_in_the_same_conversation_stays_in_the_workspace(
    tmp_path: Path,
) -> None:
    # Resuming resolves the same way as starting: the project belongs to the thread,
    # so a conversation that already exists is not a path around it — and the second
    # turn lands in the tree the first one left, work in progress included.
    inky = repo(tmp_path / "inky")
    octomate = host_with_conversations(conversations=FakeConversationManager())
    octomate.workspaces.projects = await a_registry(a_project(inky, owner_id=OWNER_ID))
    thread = await a_thread(octomate, "chat", "inky")

    first = await claude_run(octomate, thread)
    assert first.cwd is not None
    (Path(first.cwd) / "wip.py").write_text("half done")
    options = await claude_run(octomate, thread)

    assert options.cwd == first.cwd
    assert (Path(first.cwd) / "wip.py").read_text() == "half done"


async def test_a_thread_naming_an_undeclared_project_falls_back(
    tmp_path: Path,
) -> None:
    octomate = host_with_conversations(conversations=FakeConversationManager())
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
    octomate = host_with_conversations(conversations=FakeConversationManager())
    octomate.workspaces.projects = await a_registry(a_project(inky, owner_id=OWNER_ID))
    return octomate, await a_thread(octomate, "chat", "inky"), inky


async def test_claude_and_codex_receive_every_selected_checkout(tmp_path: Path) -> None:
    projects = [
        a_project(repo(tmp_path / name), owner_id=OWNER_ID)
        for name in ("primary", "additional")
    ]
    octomate = host_with_conversations(conversations=FakeConversationManager())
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
    additional = str(workspace.additional_volumes[0].path)
    assert options.cwd == str(workspace.path)
    assert workspace.home is not None
    assert workspace.environments is not None
    assert workspace.attachments is not None
    assert options.add_dirs == [
        additional,
        str(workspace.environments.path),
        str(workspace.attachments.path / str(thread.id)),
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
                str(workspace.environments.path): "write",
                str(workspace.attachments.path / str(thread.id)): "write",
            }
        }
    }
    assert additional in (call.developer_instructions or "")
