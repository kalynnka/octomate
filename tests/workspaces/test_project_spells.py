"""Gateway inspection and project selection use the registered owner's catalog.

The gateway validates a selection and records the move. The reflex graph binds
it to the destination thread; neither operation runs Git or discards files.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from pydantic import UUID7
from pydantic_ai import CallDeferred, RunContext
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage
from sqlalchemy.ext.asyncio import AsyncEngine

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
    owner_id: UUID7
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
    """Gateway spells over a persisted project catalog and registered identity."""
    root = tmp_path / "inky"
    root.mkdir()
    (root / "readme.md").write_text("hello")
    off = tmp_path / "off"
    off.mkdir()
    users, profile = await a_registered_profile()
    assert profile.user_id is not None
    workspaces = a_workspace_manager(
        projects=await a_registry(
            a_project(root, owner_id=profile.user_id),
            a_project(off, owner_id=profile.user_id, enabled=False),
        ),
        root=tmp_path,
    )
    threads = ThreadManager(nerve=Nerve(), users=users)
    thread = await threads.ensure(key, owner_id=profile.user_id)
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
        owner_id=profile.user_id,
        session=session,
        workspaces=workspaces,
        threads=threads,
        thread=thread,
    )


async def inky(harness: Harness) -> Path:
    project = await harness.workspaces.projects.get(harness.owner_id, name="inky")
    assert project is not None
    return project.root


async def test_a_visitor_is_refused_before_a_gateway_is_built(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="registered owner"):
        await a_harness(tmp_path, registered=False)


async def test_a_registered_user_inspects_the_enabled_projects(tmp_path: Path) -> None:
    harness = await a_harness(tmp_path)

    assert (await harness.session.inspect("projects")).items == (
        ProjectSummary(name="inky", description=None),
    )


async def test_gateway_project_discovery_exposes_continuation(tmp_path: Path) -> None:
    harness = await a_harness(tmp_path)
    await a_registry(a_project(tmp_path / "later", owner_id=harness.owner_id))
    page = await harness.session.inspect("projects", limit=1)
    assert [p.name for p in page] == ["inky"]
    assert page.has_more
    last = await harness.session.inspect("projects", cursor=page.next_cursor, limit=1)
    assert [p.name for p in last] == ["later"]
    assert not last.has_more
    with pytest.raises(GatewayRefusal, match="cursor"):
        await harness.session.inspect("projects", cursor="invalid")
    with pytest.raises(GatewayRefusal, match="only available for projects"):
        await harness.session.inspect("routes", limit=1)
    server = octomate_mcp(
        fixed_session(harness.session),
        harness.threads,
        nerves=harness.session.nerves,
        manager=McpManager(users=harness.threads.users, cipher=None),
        conversations=FakeConversationManager(),
        skills=SkillManager(files=FileManager()),
    )
    async with Client(server) as client:
        first = await client.call_tool(
            "gateway_inspect", {"reveal": "projects", "limit": 1}
        )
        assert "- inky" in first.data
        assert "- later" not in first.data
        assert page.next_cursor in first.data
        final = await client.call_tool(
            "gateway_inspect",
            {"reveal": "projects", "cursor": page.next_cursor, "limit": 1},
        )
        assert final.data == "- later"


async def test_project_discovery_reuses_the_gateway_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = await a_harness(tmp_path)
    lookup = AsyncMock(side_effect=AssertionError("Gateway already has its owner"))
    monkeypatch.setattr(harness.session.users, "owner", lookup)

    assert (await harness.session.inspect("projects")).items == (
        ProjectSummary(name="inky", description=None),
    )
    lookup.assert_not_called()


async def test_gateway_project_lookup_is_scoped_to_the_owner(tmp_path: Path) -> None:
    harness = await a_harness(tmp_path)
    other = await a_user("other")
    foreign = a_project(tmp_path / "private", owner_id=other.id)
    await a_registry(
        foreign,
        a_project(tmp_path / "other-inky", name="inky", owner_id=other.id),
    )

    assert (await harness.session.inspect("projects")).items == (
        ProjectSummary(name="inky", description=None),
    )
    for name in ("private", "missing"):
        with pytest.raises(GatewayRefusal, match="reveal='projects'"):
            await harness.session.teleport(hint="h", new_thread=False, project=name)
    decision = await harness.session.teleport(
        hint="h", new_thread=False, project="inky"
    )
    assert decision.project == "inky"
    assert (await inky(harness)).is_dir()
    assert not foreign.root.exists()

    with pytest.raises(FileNotFoundError, match=r"^Project not found$"):
        await harness.threads.bind(harness.thread.id, foreign)
    # A legacy foreign binding is still refused when read by the gateway.
    async with async_session() as session:
        stored = await session.get(Thread, harness.thread.id)
        assert stored is not None
        stored.project_id = foreign.id
        await session.commit()
    with pytest.raises(GatewayRefusal, match=r"^Project not found$"):
        await harness.session.teleport(hint="h", new_thread=False, project="inky")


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
    # The graph binds the selected project on the destination thread.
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

    with pytest.raises(GatewayRefusal, match="reveal='projects'"):
        await harness.session.teleport(hint="h", new_thread=False, project="kraken")
    with pytest.raises(GatewayRefusal, match="reveal='projects'"):
        await harness.session.teleport(hint="h", new_thread=False, project="off")


async def test_only_a_thread_binds_and_a_dm_is_told_to_open_one(
    tmp_path: Path,
) -> None:
    # A DM or group may host several projects; each selection needs a thread.
    harness = await a_harness(
        tmp_path, key=ThreadKey(channel_tentacle_id="im", chat_type="dm", chat_id="u1")
    )

    with pytest.raises(GatewayRefusal, match="`new_thread=true`"):
        await harness.session.teleport(hint="h", new_thread=False, project="inky")

    assert not ((await inky(harness)) / ".git").exists()


@pytest.mark.parametrize("new_thread", [False, True])
async def test_a_thread_about_a_project_names_none(
    tmp_path: Path, new_thread: bool
) -> None:
    # A teleport carries the thread's project wherever it lands, so naming one is
    # either a switch or a fresh tree that would drop the work: refused both ways.
    harness = await a_harness(tmp_path)
    project = await harness.workspaces.projects.get(harness.owner_id, name="inky")
    assert project is not None
    await harness.threads.bind(harness.thread.id, project)

    with pytest.raises(GatewayRefusal, match="never switches projects"):
        await harness.session.teleport(hint="h", new_thread=new_thread, project="inky")


async def test_a_native_session_may_list_but_neither_move_nor_dismiss(
    tmp_path: Path,
) -> None:
    harness = await a_harness(tmp_path)
    harness.session.native = True

    assert (await harness.session.inspect("projects")).items == (
        ProjectSummary(name="inky", description=None),
    )
    with pytest.raises(GatewayRefusal, match="requires a new destination"):
        await harness.session.teleport(hint="h", new_thread=False, project="inky")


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

    assert not await session.inspect("projects")
    with pytest.raises(RuntimeError):
        await session.teleport(hint="h", new_thread=False, project="inky")


async def test_mcp_tools_report_project_refusals(tmp_path: Path) -> None:
    harness = await a_harness(tmp_path)
    async with Client(core_tool_server(harness.session)) as client:
        with pytest.raises(ToolError, match="No project called"):
            await client.call_tool(
                "gateway_teleport",
                {"hint": "into missing", "project": "missing", "new_thread": False},
            )
        assert "gateway_dismiss" not in {
            tool.name for tool in await client.list_tools()
        }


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
        with pytest.raises(ToolError, match="reveal='projects'"):
            await client.call_tool(
                "gateway_teleport",
                {
                    "hint": "h",
                    "destination": None,
                    "new_thread": False,
                    "project": "kraken",
                },
            )
        assert "gateway_dismiss" not in {
            tool.name for tool in await client.list_tools()
        }
        project = await harness.workspaces.projects.get(harness.owner_id, name="inky")
        assert project is not None
        await harness.threads.bind(harness.thread.id, project)

    assert listed.data == "- inky"
