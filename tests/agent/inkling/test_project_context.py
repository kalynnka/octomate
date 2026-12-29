"""Inkling works inside its thread's project.

Claude and Codex each discover `AGENTS.md`/`CLAUDE.md` natively, from the directory
they dispatch into. Inkling has no directory at all, so which repo it is answering
about is its thread's project and nothing else: the run mounts that project's own
instructions, the tools to act in it, and records the root it ran in. With no project,
the run is a conversation with user memory but no project instructions or tools.
"""

from __future__ import annotations

import json
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path

import pytest
from fastapi import UploadFile
from pydantic_ai.capabilities import Toolset
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.messages import InstructionDeltaPart, ModelMessage, ToolReturnPart
from pydantic_ai.models.function import (
    AgentInfo,
    DeltaToolCall,
    DeltaToolCalls,
    FunctionModel,
)
from pydantic_ai.tools import DeferredToolRequests, DeferredToolResults
from pydantic_ai.toolsets import ApprovalRequiredToolset
from pydantic_ai.workspaces import LocalWorkspaceBackend
from pydantic_ai_harness.file_system import FileSystemToolset
from pydantic_ai_harness.repo_context import RepoContext
from pydantic_ai_harness.shell import ShellToolset
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.database import async_session
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.project import Project
from octomate.schemas.runs import AgentRun
from octomate.schemas.thread import Thread, ThreadKey
from octomate.schemas.user import User
from octomate.tentacles.agent import AgentDeps
from tentacles.inkling import InklingTentacle
from tentacles.inkling.agent import Agent
from tentacles.inkling.base import InklingOutput
from tentacles.inkling.prompts import SYSTEM_PROMPT
from tentacles.inkling.workspace import HabitatWorkspace, HabitatWorkspaceBackend
from tests.support.agents import inkling_config
from tests.support.invocations import a_native_invocation, invocation_for, volume_for
from tests.support.managers import a_project, a_registry

ADDRESS = ChannelAddress(
    channel_tentacle_id="im", chat_type="dm", chat_id="alice", user_id="alice"
)
STR_OUTPUT: list[type[str] | type[DeferredToolRequests]] = [str, DeferredToolRequests]


OWNER_ID = uuid7()


@pytest.fixture(autouse=True)
async def _db(in_memory_engine: AsyncEngine) -> None:
    async with async_session() as session:
        session.add(User(id=OWNER_ID, username="workspace-owner"))
        await session.commit()


@dataclass
class Scripted:
    """An inkling agent over a model that answers "done" and keeps what each run
    sent it — the instructions it was given, and the tools it was offered."""

    instructions: list[str] = field(default_factory=list)
    tools: list[list[str]] = field(default_factory=list)

    def agent(self) -> Agent[AgentDeps, InklingOutput]:
        async def respond(
            messages: list[ModelMessage], info: AgentInfo
        ) -> AsyncIterator[str]:
            self.instructions.append(info.instructions or "")
            self.tools.append([tool.name for tool in info.function_tools])
            yield "done"

        return Agent(
            FunctionModel(stream_function=respond, model_name="scripted"),
            deps_type=AgentDeps,
            output_type=STR_OUTPUT,
            system_prompt=SYSTEM_PROMPT,
        )


def a_repo(path: Path, instructions: str) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "AGENTS.md").write_text(instructions)
    return path


async def a_thread(octomate: Octomate, chat_id: str, project: str = "") -> Thread:
    """A persisted thread, optionally in a registered project — both its thread row and
    the project it references have to exist, since each is a real foreign key."""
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


async def inkling_run(octomate: Octomate, thread: Thread, scripted: Scripted) -> None:
    """Drive one inkling run through the real react graph."""
    tentacle = octomate.tentacles.get("inkling")
    if tentacle is None:
        tentacle = InklingTentacle(
            "inkling",
            octomate,
            config=inkling_config("scripted"),
            agent=scripted.agent(),
            deps=octomate.managers,
        )
    assert isinstance(tentacle, InklingTentacle)
    async with invocation_for(
        tentacle, conversation_address=ADDRESS, thread_id=thread.id, owner_id=OWNER_ID
    ) as invocation:
        await tentacle.run(
            "what is this repo?",
            conversation_address=ADDRESS,
            invocation=invocation,
            output_type=STR_OUTPUT,
        )


async def runs_of(octomate: Octomate, thread: Thread) -> list[AgentRun]:
    conversation = await octomate.conversations.ensure(
        thread.id, agent_tentacle_id="inkling"
    )
    return list(conversation.runs)


async def test_a_run_in_a_project_carries_that_project_s_instructions(
    tmp_path: Path,
) -> None:
    inky = a_repo(tmp_path / "inky", "Never commit without asking.")
    octomate = Octomate()
    octomate.workspaces.projects = await a_registry(a_project(inky, owner_id=OWNER_ID))
    scripted = Scripted()

    await inkling_run(octomate, await a_thread(octomate, "chat", "inky"), scripted)

    assert "Never commit without asking." in scripted.instructions[-1]
    assert "Persistent dependency storage:" in scripted.instructions[-1]
    assert (
        "Use package managers to create, update and reuse" in scripted.instructions[-1]
    )


async def test_binding_projects_appends_workspace_instructions_once(
    tmp_path: Path,
) -> None:
    projects = [
        a_project(a_repo(tmp_path / name, name), owner_id=OWNER_ID)
        for name in ("primary", "additional")
    ]
    octomate = Octomate()
    octomate.workspaces.projects = await a_registry(*projects)
    thread = await a_thread(octomate, "chat")
    scripted = Scripted()

    await inkling_run(octomate, thread, scripted)
    thread = await octomate.threads.bind(
        thread.id, projects[0], additional_projects=projects[1:]
    )
    await inkling_run(octomate, thread, scripted)
    await inkling_run(octomate, thread, scripted)

    first, bound, repeated = scripted.instructions
    assert first == bound == repeated
    _, assignment, follow_up = await runs_of(octomate, thread)
    changes = {
        str(part.id): part.content
        for message in assignment.messages
        for part in message.parts
        if isinstance(part, InstructionDeltaPart) and part.content
    }
    assert (
        "Persistent dependency storage:"
        in changes["capability:dependency-environments"]
    )
    assert '"name": "additional"' in changes["capability:workspace-projects"]
    assert "primary" in changes["capability:repo_context"]
    assert not any(
        isinstance(part, InstructionDeltaPart)
        for message in follow_up.messages
        for part in message.parts
    )


async def test_a_run_in_a_project_can_act_in_it(tmp_path: Path) -> None:
    # The filesystem and shell stay native: a nested approval inside run_code cannot
    # suspend into Inkling's human-review loop, while a native call can.
    inky = a_repo(tmp_path / "inky", "Never commit without asking.")
    octomate = Octomate()
    octomate.workspaces.projects = await a_registry(a_project(inky, owner_id=OWNER_ID))
    scripted = Scripted()

    await inkling_run(octomate, await a_thread(octomate, "chat", "inky"), scripted)

    assert set(scripted.tools[-1]) == {
        "load_capability",
        "write_memory",
        "read_memory",
        "delete_memory",
        "search_memory",
        "read_file",
        "write_file",
        "edit_file",
        "list_directory",
        "search_files",
        "find_files",
        "create_directory",
        "file_info",
        "run_command",
        "start_command",
        "check_command",
        "stop_command",
    }


async def test_project_file_calls_defer_for_user_approval(tmp_path: Path) -> None:
    inky = a_repo(tmp_path / "inky", "Never commit without asking.")
    octomate = Octomate()
    octomate.workspaces.projects = await a_registry(a_project(inky, owner_id=OWNER_ID))
    thread = await a_thread(octomate, "chat", "inky")

    async def request_file(
        _messages: list[ModelMessage], _info: AgentInfo
    ) -> AsyncIterator[DeltaToolCalls]:
        yield {
            0: DeltaToolCall(
                name="read_file",
                json_args='{"path":"AGENTS.md"}',
                tool_call_id="read-1",
            )
        }

    agent: Agent[AgentDeps, InklingOutput] = Agent(
        FunctionModel(stream_function=request_file, model_name="scripted"),
        deps_type=AgentDeps,
        output_type=STR_OUTPUT,
        system_prompt=SYSTEM_PROMPT,
    )
    tentacle = InklingTentacle(
        "inkling",
        octomate,
        config=inkling_config("scripted"),
        agent=agent,
        deps=octomate.managers,
    )

    async with invocation_for(
        tentacle, conversation_address=ADDRESS, thread_id=thread.id, owner_id=OWNER_ID
    ) as invocation:
        result = await tentacle.run(
            "read the instructions",
            conversation_address=ADDRESS,
            invocation=invocation,
            output_type=STR_OUTPUT,
        )

    assert isinstance(result.output, DeferredToolRequests)
    assert [approval.tool_name for approval in result.output.approvals] == ["read_file"]


@pytest.fixture
async def attachment_app() -> AsyncIterator[Octomate]:
    app = Octomate()
    try:
        yield app
    finally:
        await app.habitats.close()


@pytest.mark.parametrize("cold_reentry", [False, True])
async def test_attachment_read_approval_and_thread_reentry(
    attachment_app: Octomate, cold_reentry: bool
) -> None:
    octomate = attachment_app
    inky = a_repo(
        octomate.volumes.owner_root(OWNER_ID) / "projects" / "inky",
        "Project instructions",
    )
    octomate.workspaces.projects = await a_registry(a_project(inky, owner_id=OWNER_ID))
    thread = await a_thread(octomate, "attachments", "inky")
    stored = await octomate.files.write(
        UploadFile(BytesIO(b"retained attachment contents"), filename="notes.txt"),
        owner_id=OWNER_ID,
    )
    path = ""
    requests = 0
    results: list[str] = []
    tool = "write_file"

    async def respond(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | DeltaToolCalls]:
        nonlocal requests
        requests += 1
        if requests % 2:
            yield {
                0: DeltaToolCall(
                    name=tool,
                    json_args=json.dumps(
                        {"path": path, "content": "edited attachment"}
                        if tool == "write_file"
                        else {"path": path}
                    ),
                    tool_call_id=f"read-{requests}",
                )
            }
        else:
            returned = [
                part
                for message in messages
                for part in message.parts
                if isinstance(part, ToolReturnPart) and part.tool_name == tool
            ]
            results.append(returned[-1].model_response_str())
            if tool == "read_file":
                assert "edited attachment" in results[-1]
            yield "done"

    agent: Agent[AgentDeps, InklingOutput] = Agent(
        FunctionModel(stream_function=respond, model_name="scripted"),
        deps_type=AgentDeps,
        output_type=STR_OUTPUT,
    )
    tentacle = InklingTentacle(
        "inkling",
        octomate,
        config=inkling_config("scripted"),
        agent=agent,
        deps=octomate.managers,
    )
    invocation_ids = set()
    for turn in range(2):
        tool = "write_file" if turn == 0 else "read_file"
        async with invocation_for(
            tentacle,
            conversation_address=ADDRESS,
            thread_id=thread.id,
            owner_id=OWNER_ID,
        ) as invocation:
            invocation_ids.add(invocation.id)
            prompt = await octomate.threads.prepare_prompt(
                "edit then read the attachment",
                [stored.id] if turn == 0 else [],
                invocation=invocation,
            )
            if turn == 0:
                assert isinstance(prompt, list)
                assert isinstance(prompt[1], str)
                path = prompt[1].split(": ", 1)[1]
            assert prompt is not None
            result = await tentacle.run(
                prompt,
                conversation_address=ADDRESS,
                invocation=invocation,
            )
            assert isinstance(result.output, DeferredToolRequests)
            assert [call.tool_name for call in result.output.approvals] == [tool]
            call_id = result.output.approvals[0].tool_call_id
            assert len(results) == turn
        async with invocation_for(
            tentacle,
            conversation_address=ADDRESS,
            thread_id=thread.id,
            owner_id=OWNER_ID,
        ) as resumed:
            invocation_ids.add(resumed.id)
            result = await tentacle.run(
                conversation_address=ADDRESS,
                invocation=resumed,
                deferred_tool_results=DeferredToolResults(approvals={call_id: True}),
            )
            assert result.output == "done"
        if turn == 0 and cold_reentry:
            for pool in octomate.habitats.pools.values():
                for residence in pool.residences.values():
                    await pool.stop(residence)
                    assert residence.status.phase == "stopped"
    assert len(invocation_ids) == 4
    assert len(results) == 2
    assert (
        await octomate.files.read(stored.id, owner_id=OWNER_ID)
        == b"retained attachment contents"
    )


async def test_a_chat_run_keeps_project_tools_unavailable(
    tmp_path: Path,
) -> None:
    # Preparing a chat directory does not enable the project toolset.
    a_repo(tmp_path / "inky", "Never commit without asking.")
    octomate = Octomate()
    scripted = Scripted()

    await inkling_run(octomate, await a_thread(octomate, "chat"), scripted)

    assert set(scripted.tools[-1]) == {
        "load_capability",
        "write_memory",
        "read_memory",
        "delete_memory",
        "search_memory",
    }


def test_every_capability_is_rooted_at_the_workspace(tmp_path: Path) -> None:
    # One root and no other: a capability pointed anywhere else is a way out of the
    # workspace — the project's own checkout included, and `extra_roots` would be a
    # second place to write.
    workspace = tmp_path / "workspaces" / "t1"
    host = Octomate()
    tentacle = InklingTentacle(
        "inkling",
        host,
        config=inkling_config("scripted"),
        agent=Scripted().agent(),
        deps=host.managers,
    )

    local_workspace, repo_context, files, shell = tentacle.workspace_capabilities(
        a_native_invocation(
            Conversation(thread_id=uuid7(), agent_tentacle_id="inkling"), workspace
        )
    )

    assert isinstance(local_workspace, HabitatWorkspace)
    assert local_workspace.invocation.cwd == workspace
    assert isinstance(repo_context, RepoContext)
    assert isinstance(files, Toolset)
    assert isinstance(files.toolset, ApprovalRequiredToolset)
    assert isinstance(files.toolset.wrapped, FileSystemToolset)
    assert isinstance(shell, Toolset)
    assert isinstance(shell.toolset, ApprovalRequiredToolset)
    assert isinstance(shell.toolset.wrapped, ShellToolset)
    assert repo_context.home_dir is None
    assert vars(files.toolset.wrapped)["_root_spelling"] == str(workspace)
    # The repo's own instructions reach the model, and the model has a shell — the
    # provider keys this process runs on are not the project's to spend.
    assert "ANTHROPIC_*" in vars(shell.toolset.wrapped)["_denied_env_patterns"]


async def test_outside_every_project_nothing_is_loaded(tmp_path: Path) -> None:
    # The repo is on disk, and inkling still knows nothing about it: a directory is a
    # project because the registry says so, not because a file sits in it.
    a_repo(tmp_path / "inky", "Never commit without asking.")
    octomate = Octomate()
    scripted = Scripted()

    await inkling_run(octomate, await a_thread(octomate, "chat"), scripted)

    assert "Never commit without asking." not in scripted.instructions[-1]


async def test_two_projects_never_see_each_other_s_instructions(
    tmp_path: Path,
) -> None:
    inky = a_repo(tmp_path / "inky", "inky is the checkout this instance runs from.")
    kraken = a_repo(tmp_path / "kraken", "kraken is the second checkout.")
    octomate = Octomate()
    octomate.workspaces.projects = await a_registry(
        a_project(inky, owner_id=OWNER_ID), a_project(kraken, owner_id=OWNER_ID)
    )
    scripted = Scripted()

    await inkling_run(octomate, await a_thread(octomate, "one", "inky"), scripted)
    await inkling_run(octomate, await a_thread(octomate, "two", "kraken"), scripted)

    first, second = scripted.instructions
    assert "inky is" in first
    assert "kraken is" not in first
    assert "kraken is" in second
    assert "inky is" not in second


async def test_nothing_above_the_project_root_is_loaded(tmp_path: Path) -> None:
    # The walk-up is off, so an ancestor's instructions stay out — the operator's own
    # `~/.claude/CLAUDE.md` is what that rule is really protecting.
    (tmp_path / "AGENTS.md").write_text("the operator's private rules")
    inky = a_repo(tmp_path / "inky", "inky's own rules")
    octomate = Octomate()
    octomate.workspaces.projects = await a_registry(a_project(inky, owner_id=OWNER_ID))
    scripted = Scripted()

    await inkling_run(octomate, await a_thread(octomate, "chat", "inky"), scripted)

    assert "inky's own rules" in scripted.instructions[-1]
    assert "the operator's private rules" not in scripted.instructions[-1]


async def test_a_disabled_project_reaches_no_run(tmp_path: Path) -> None:
    # A root disk has lost is nowhere to work. The thread keeps the project it was
    # filed under, and the run is one in no project — instructions and all. Another
    # project stays enabled so the registry is not simply empty.
    inky = a_repo(tmp_path / "inky", "Never commit without asking.")
    octomate = Octomate()
    octomate.workspaces.projects = await a_registry(
        a_project(inky, owner_id=OWNER_ID),
        a_project(a_repo(tmp_path / "kraken", "kraken's rules"), owner_id=OWNER_ID),
    )
    scripted = Scripted()
    thread = await a_thread(octomate, "chat", "inky")
    async with async_session() as session:
        project = await session.one(
            Project, expressions=[Project["id"] == thread.project_id]
        )
        project.enabled = False
        await session.commit()

    await inkling_run(octomate, thread, scripted)

    assert "Never commit without asking." not in scripted.instructions[-1]
    [run] = await runs_of(octomate, thread)
    assert run.cwd is not None
    assert not run.cwd.exists()


async def test_a_run_in_a_project_records_its_workspace(tmp_path: Path) -> None:
    inky = a_repo(tmp_path / "inky", "inky's own rules")
    octomate = Octomate()
    octomate.workspaces.projects = await a_registry(a_project(inky, owner_id=OWNER_ID))
    thread = await a_thread(octomate, "chat", "inky")

    await inkling_run(octomate, thread, Scripted())

    [run] = await runs_of(octomate, thread)
    assert run.cwd == (await volume_for(octomate.workspaces, thread.id, OWNER_ID)).path


async def test_a_run_outside_every_project_records_its_temporary_directory() -> None:
    octomate = Octomate()
    thread = await a_thread(octomate, "chat")

    await inkling_run(octomate, thread, Scripted())

    [run] = await runs_of(octomate, thread)
    assert run.cwd is not None
    assert not run.cwd.exists()


async def test_file_tools_cover_selected_projects_and_reject_other_trees(
    tmp_path: Path,
) -> None:
    projects = [
        a_project(a_repo(tmp_path / name, name), owner_id=OWNER_ID)
        for name in ("primary", "additional")
    ]
    octomate = Octomate()
    octomate.workspaces.projects = await a_registry(*projects)
    thread = await octomate.threads.ensure(
        ThreadKey(channel_tentacle_id="im", chat_type="thread", chat_id="multi"),
        project=projects[0],
        additional_projects=projects[1:],
        owner_id=OWNER_ID,
    )
    scripted = Scripted()
    await inkling_run(octomate, thread, scripted)
    assert '"name": "additional"' in scripted.instructions[0]
    tentacle = octomate.tentacles["inkling"]
    assert isinstance(tentacle, InklingTentacle)
    async with invocation_for(
        tentacle, conversation_address=ADDRESS, thread_id=thread.id, owner_id=OWNER_ID
    ) as invocation:
        capability = next(
            item
            for item in tentacle.workspace_capabilities(invocation)
            if isinstance(item, Toolset)
        )
        assert isinstance(capability, Toolset)
        assert isinstance(capability.toolset, ApprovalRequiredToolset)
        tools = capability.toolset.wrapped
        assert isinstance(tools, FileSystemToolset)
        backend = LocalWorkspaceBackend(str(invocation.cwd))
        additional = invocation.workspace.storage.additional_volumes[0].path
        (additional / "proof.txt").write_text("second project")
        assert "second project" in await tools.read_file(
            str(additional / "proof.txt"), workspace=backend
        )
        await tools.write_file(
            str(additional / "written.txt"), "updated", workspace=backend
        )
        assert (additional / "written.txt").read_text() == "updated"
        result = await HabitatWorkspaceBackend(invocation).run(
            [sys.executable, "-c", "import tempfile; print(tempfile.gettempdir())"]
        )
        assert result.exit_code == 0
        tmp = Path(result.stdout.strip())
        assert invocation.workspace.storage.tmp is not None
        assert (
            tmp == invocation.workspace.mounts[invocation.workspace.storage.tmp.id].root
        )
        await tools.write_file(str(tmp / "result.txt"), "report", workspace=backend)
        assert (tmp / "result.txt").read_text() == "report"
        ref = invocation.workspace.reference(str(tmp / "result.txt"))
        assert ref.volume_id == invocation.workspace.storage.tmp.id
        assert ref.relative_path == Path(str(thread.id), "result.txt")
        with pytest.raises(ModelRetry, match="allowed pattern"):
            await tools.write_file(
                str(tmp.parent / "outside.txt"), "no", workspace=backend
            )
        unrelated = additional.parent / "unselected"
        unrelated.mkdir()
        (unrelated / "secret.txt").write_text("private")
        (additional / "escape").symlink_to(unrelated, target_is_directory=True)
        for path in (unrelated / "secret.txt", additional / "escape/secret.txt"):
            with pytest.raises(ModelRetry, match="allowed pattern"):
                await tools.read_file(str(path), workspace=backend)
