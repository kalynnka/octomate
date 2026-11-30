"""A chat thread says which project it is about, on every driven runtime.

Three operations, all gateway spells: the `projects` facet of `inspect`, `teleport`
with a `project`, and `dismiss`. They ride the identity the gateway already carries — a registered
user or a visitor, a driven turn or a native session, a thread or none — so the
gate is a refusal in the tool body rather than a tool that comes and goes. The
gateway validates the project and the ref and records the move; binding the thread
is the graph's, on the thread that turns out to be landed in. The ref is resolved
against the mirror *before* any move, because a thread binds once — a branch that
turns out not to exist has to leave the thread free to ask again for the one that
was meant. A `dismiss` is recorded the same way and performed by the graph once the
turn is out of the tree.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import cast

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from pydantic_ai import CallDeferred, RunContext
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate.config.mirrors import MirrorsConfig
from octomate.database import async_session
from octomate.managers import ThreadManager, UserManager
from octomate.managers.files import FileManager
from octomate.managers.gateway import GatewayRefusal, OctomateSession
from octomate.managers.mcp import McpManager
from octomate.managers.skills import SkillManager
from octomate.managers.workspaces import WorkspaceManager
from octomate.mcp.server import octomate_mcp
from octomate.nerve import Nerve, Nerves
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.thread import Thread, ThreadKey
from octomate.schemas.triage import ProjectSummary, TeleportDecision
from octomate.schemas.user import UserProfile
from octomate.schemas.volumes.git import run_git
from octomate.tentacles.inkling.mcp import OctomateTools
from octomate.types.json import JsonObject
from tests.support.managers import (
    FakeConversationManager,
    FakeThreadManager,
    a_project,
    a_registry,
    a_workspace_manager,
    fixed_session,
)
from tests.support.mcp import core_tool_server
from tests.support.users import a_user

CHAT = ThreadKey(
    channel_tentacle_id="im", chat_type="thread", chat_id="c", channel_thread_id="t1"
)
FAKE_CONTEXT = cast(RunContext[None], None)


@pytest.fixture(autouse=True)
async def _db(in_memory_engine: AsyncEngine) -> None:
    return


@dataclass
class Harness:
    session: OctomateSession
    workspaces: WorkspaceManager
    threads: ThreadManager
    thread: Thread


async def a_registered_profile() -> tuple[UserManager, UserProfile]:
    await a_user("someone", profiles={"im": "U1"})
    users = UserManager()
    async with async_session() as session:
        profile = await session.one_or_none(
            UserProfile, expressions=[UserProfile["channel_user_id"] == "U1"]
        )
    assert profile is not None
    return users, profile


async def a_harness(
    tmp_path: Path, *, registered: bool = True, key: ThreadKey = CHAT
) -> Harness:
    """The spells over real collaborators: the registry is what makes a name a
    project, and the mirror is what a ref has to resolve against. The session is
    one driven turn's, speaking for a registered user unless told otherwise."""
    root = tmp_path / "inky"
    root.mkdir()
    (root / "readme.md").write_text("hello")
    off = tmp_path / "off"
    off.mkdir()
    workspaces = a_workspace_manager(
        projects=await a_registry(a_project(root), a_project(off, enabled=False)),
        mirror_config=MirrorsConfig(),
        root=tmp_path,
    )
    users, profile = await a_registered_profile()
    threads = ThreadManager(nerve=Nerve(), users=users)
    thread = await threads.ensure(key)
    session = OctomateSession(
        nerves=Nerves(),
        channel_routes={},
        current_agent_id="inkling",
        users=users,
        user_profile=(
            profile
            if registered
            else UserProfile(channel_tentacle_id="im", channel_user_id="U-visitor")
        ),
        conversation_address=ChannelAddress(
            key.channel_tentacle_id,
            key.chat_type,
            key.chat_id,
            "U1",
            key.channel_thread_id,
        ),
        thread_id=thread.id,
        threads=threads,
        workspaces=workspaces,
    )
    return Harness(
        session=session, workspaces=workspaces, threads=threads, thread=thread
    )


async def inky(harness: Harness) -> Path:
    project = await harness.workspaces.projects.get("inky")
    assert project is not None
    return harness.workspaces.mirrors.path(project)


async def test_a_visitor_is_refused_the_projects_and_the_move(tmp_path: Path) -> None:
    # The old gate, as a refusal rather than a tool that comes and goes.
    harness = await a_harness(tmp_path, registered=False)

    with pytest.raises(GatewayRefusal, match="no registered user"):
        await harness.session.inspect("projects")
    with pytest.raises(GatewayRefusal, match="no registered user"):
        await harness.session.teleport(
            hint="into inky", new_thread=False, project="inky"
        )


async def test_a_registered_user_inspects_the_enabled_projects(tmp_path: Path) -> None:
    harness = await a_harness(tmp_path)

    assert await harness.session.inspect("projects") == [
        ProjectSummary(name="inky", description=None)
    ]


async def test_a_teleport_into_a_project_validates_it_and_records_the_move(
    tmp_path: Path,
) -> None:
    harness = await a_harness(tmp_path)

    decision = await harness.session.teleport(
        hint="into inky", new_thread=False, project="inky"
    )

    here = harness.session.conversation_address
    assert here is not None
    assert decision == TeleportDecision(
        agent_id="inkling",
        hint="into inky",
        destination=here,
        new_thread=False,
        project="inky",
    )
    assert harness.session.decision is decision
    # Nothing bound yet: that is the graph's, on the thread it lands in. The mirror
    # is synced here, which is what a ref has to resolve against.
    unbound = await harness.threads.get(harness.thread.id)
    assert unbound is not None
    assert unbound.project_id is None
    assert not harness.workspaces.volumes_dir.exists()
    assert (await inky(harness)).is_dir()


async def test_staying_put_without_a_project_is_the_agent_carrying_on(
    tmp_path: Path,
) -> None:
    harness = await a_harness(tmp_path)

    with pytest.raises(GatewayRefusal, match="you carrying on"):
        await harness.session.teleport(hint="staying", new_thread=False)


async def test_an_unregistered_project_is_refused_with_the_list(
    tmp_path: Path,
) -> None:
    # Listing what there is, because the model can fix this itself; a disabled
    # project is neither bindable nor listed.
    harness = await a_harness(tmp_path)

    with pytest.raises(GatewayRefusal, match=r"Available: inky\."):
        await harness.session.teleport(hint="h", new_thread=False, project="kraken")
    with pytest.raises(GatewayRefusal, match=r"Available: inky\."):
        await harness.session.teleport(hint="h", new_thread=False, project="off")


async def test_a_ref_that_does_not_resolve_is_refused_before_any_move(
    tmp_path: Path,
) -> None:
    # The ordering that matters: a thread binds once, so checking the ref after
    # the move would spend the one bind on a branch that was never there.
    harness = await a_harness(tmp_path)

    with pytest.raises(GatewayRefusal, match="no 'nope' to start from"):
        await harness.session.teleport(
            hint="h", new_thread=False, project="inky", ref="nope"
        )

    assert harness.session.decision is None
    # And the branch that was meant can still be named.
    await run_git("branch", "feat/theirs", cwd=await inky(harness))
    decision = await harness.session.teleport(
        hint="h", new_thread=False, project="inky", ref="feat/theirs"
    )
    assert decision.ref == "feat/theirs"


async def test_only_a_thread_binds_and_a_dm_is_told_to_open_one(
    tmp_path: Path,
) -> None:
    # Refused before the mirror is even synced: a DM or a group outlives every
    # project in it, and the way out is a sub-thread — `destination` `thread`.
    harness = await a_harness(
        tmp_path, key=ThreadKey(channel_tentacle_id="im", chat_type="dm", chat_id="u1")
    )

    with pytest.raises(GatewayRefusal, match="`new_thread=true`"):
        await harness.session.teleport(hint="h", new_thread=False, project="inky")

    assert not (await inky(harness)).exists()


@pytest.mark.parametrize("new_thread", [False, True])
async def test_a_thread_about_a_project_names_none(
    tmp_path: Path, new_thread: bool
) -> None:
    # A teleport carries the thread's project wherever it lands, so naming one is
    # either a switch or a fresh tree that would drop the work: refused both ways.
    harness = await a_harness(tmp_path)
    project = await harness.workspaces.projects.get("inky")
    assert project is not None
    await harness.threads.bind(harness.thread.id, project)

    with pytest.raises(GatewayRefusal, match="never switches projects"):
        await harness.session.teleport(hint="h", new_thread=new_thread, project="inky")


@pytest.mark.parametrize("registered", [False, True])
async def test_a_bound_threads_agent_may_dismiss_its_workspace(
    tmp_path: Path, registered: bool
) -> None:
    # Recorded, not done: the release is the graph's once the turn is out of the
    # tree. The requesting user identifies which tree may be released.
    harness = await a_harness(tmp_path, registered=registered)
    project = await harness.workspaces.projects.get("inky")
    assert project is not None
    await harness.threads.bind(harness.thread.id, project)

    if not registered:
        with pytest.raises(GatewayRefusal, match="no registered user"):
            await harness.session.dismiss()
        assert not harness.session.dismissing
        return

    sentence = await harness.session.dismiss()

    assert harness.session.dismissing
    assert sentence.startswith("Releasing this thread's workspace when this turn ends")


async def test_a_thread_about_no_project_has_nothing_to_dismiss(tmp_path: Path) -> None:
    harness = await a_harness(tmp_path)

    with pytest.raises(GatewayRefusal, match="about no project"):
        await harness.session.dismiss()

    assert not harness.session.dismissing


async def test_a_native_session_may_list_but_neither_move_nor_dismiss(
    tmp_path: Path,
) -> None:
    harness = await a_harness(tmp_path)
    harness.session.native = True

    assert await harness.session.inspect("projects") == [
        ProjectSummary(name="inky", description=None)
    ]
    with pytest.raises(GatewayRefusal, match="requires a new destination"):
        await harness.session.teleport(hint="h", new_thread=False, project="inky")
    with pytest.raises(GatewayRefusal, match="lives in your terminal"):
        await harness.session.dismiss()


async def test_a_gateway_without_a_thread_can_list_projects_but_not_move_or_dismiss() -> (
    None
):
    users, profile = await a_registered_profile()
    threads = FakeThreadManager(users=users)
    session = OctomateSession(
        nerves=Nerves(),
        channel_routes={},
        current_agent_id="inkling",
        users=users,
        user_profile=profile,
        conversation_address=ChannelAddress("im", "thread", "room", "U1", "thread"),
        threads=threads,
        workspaces=a_workspace_manager(),
    )

    assert await session.inspect("projects") == []
    with pytest.raises(RuntimeError):
        await session.teleport(hint="h", new_thread=False, project="inky")
    with pytest.raises(RuntimeError):
        await session.dismiss()


async def test_mcp_tools_report_project_refusals(tmp_path: Path) -> None:
    harness = await a_harness(tmp_path, registered=False)
    async with Client(core_tool_server(harness.session)) as client:
        with pytest.raises(ToolError, match="no registered user"):
            await client.call_tool("gateway_inspect", {"reveal": "projects"})
        with pytest.raises(ToolError, match="no registered user"):
            await client.call_tool(
                "gateway_teleport",
                {"hint": "into inky", "project": "inky", "new_thread": False},
            )
        with pytest.raises(ToolError, match="about no project"):
            await client.call_tool("gateway_dismiss", {})


async def test_inkling_defers_the_move_for_the_graph_to_perform(tmp_path: Path) -> None:
    harness = await a_harness(tmp_path)
    async with Client(core_tool_server(harness.session)) as client:

        async def call(
            name: str, args: JsonObject, *, metadata: JsonObject | None = None
        ):
            result = await client.call_tool(name, args, meta=metadata)
            return result.data

        with pytest.raises(CallDeferred) as deferred:
            await OctomateTools.call(
                RunContext(deps=None, model=TestModel(), usage=RunUsage()),
                call,
                "gateway_teleport",
                {"hint": "into inky", "project": "inky", "new_thread": False},
            )

    assert harness.session.conversation_address is not None
    assert deferred.value.metadata == {
        "kind": "teleport",
        "hint": "into inky",
        "destination": asdict(harness.session.conversation_address),
        "new_thread": False,
        "project": "inky",
        "ref": "",
        "resume": False,
    }
    # Nothing bound yet: that is the graph's, on the thread it lands in.
    unbound = await harness.threads.get(harness.thread.id)
    assert unbound is not None
    assert unbound.project_id is None


async def test_an_mcp_runtime_reads_the_list_and_hears_a_refusal_as_a_tool_error(
    tmp_path: Path,
) -> None:
    harness = await a_harness(tmp_path)
    server = octomate_mcp(
        fixed_session(harness.session),
        FakeThreadManager(),
        nerves=harness.session.nerves,
        manager=McpManager(users=harness.threads.users, cipher=None),
        conversations=FakeConversationManager(),
        skills=SkillManager(files=FileManager()),
    )

    async with Client(server) as client:
        listed = await client.call_tool("gateway_inspect", {"reveal": "projects"})
        with pytest.raises(ToolError, match=r"Available: inky\."):
            await client.call_tool(
                "gateway_teleport",
                {
                    "hint": "h",
                    "destination": None,
                    "new_thread": False,
                    "project": "kraken",
                },
            )
        with pytest.raises(ToolError, match="about no project"):
            await client.call_tool("gateway_dismiss", {})
        project = await harness.workspaces.projects.get("inky")
        assert project is not None
        await harness.threads.bind(harness.thread.id, project)
        dismissed = await client.call_tool("gateway_dismiss", {})

    assert listed.data == "- inky"
    assert harness.session.dismissing
    assert str(dismissed.data).startswith("Releasing this thread's workspace")
