from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from unittest.mock import AsyncMock

import pytest
from uuid_utils.compat import uuid7

from octomate.config.habitat import SbxHabitatConfig
from octomate.events import HabitatProgressEvent
from octomate.habitat.sbx import SbxHabitat
from octomate.managers.habitat import HabitatError, HabitatPool
from octomate.nerve import Nerve, UserTopic
from octomate.schemas.habitat import InvocationScope
from tests.habitat.test_contracts import IMAGE
from tests.support.managers import a_workspace_manager
from tests.support.nerve import held


@pytest.fixture
async def pool(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[HabitatPool]:
    workspaces = a_workspace_manager()
    pool = HabitatPool(
        name="default",
        config=SbxHabitatConfig(image=IMAGE, idle_timeout=60),
        nerve=Nerve(),
        workspaces=workspaces,
        volumes=workspaces.volumes,
    )

    monkeypatch.setattr(SbxHabitat, "prepare", AsyncMock())
    monkeypatch.setattr(SbxHabitat, "stop", AsyncMock())
    try:
        yield pool
    finally:
        await pool.close()


@pytest.fixture
def owners() -> list[InvocationScope]:
    return [InvocationScope(user_id=uuid7(), conversation_id=uuid7()) for _ in range(8)]


async def test_active_user_habitats_are_not_capped(
    pool: HabitatPool, owners: list[InvocationScope]
) -> None:
    async with AsyncExitStack() as stack:
        states = await asyncio.gather(
            *(stack.enter_async_context(pool.enter(scope, uuid7())) for scope in owners)
        )
        assert len(states) == 8
        assert len({state.habitat.id for state in states}) == 8
        assert all(state.status.phase == "ready" for state in states)
        assert all(len(state.invocations) == 1 for state in states)
        assert all(state.idle is None for state in states)


async def test_new_users_do_not_evict_an_idle_habitat(
    pool: HabitatPool, owners: list[InvocationScope]
) -> None:
    idle, *incoming = owners
    async with pool.enter(idle, uuid7()) as state:
        pass
    timer = state.idle
    assert timer is not None
    async with AsyncExitStack() as stack:
        for scope in incoming:
            await stack.enter_async_context(pool.enter(scope, uuid7()))
        assert state.idle is timer
        assert not timer.cancelled()
        assert state.status.phase == "ready"
        assert pool.status(idle).phase == "ready"


async def test_failed_stop_does_not_block_another_user(
    pool: HabitatPool,
    owners: list[InvocationScope],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, incoming = owners[:2]
    async with pool.enter(first, uuid7()):
        pass
    with monkeypatch.context() as patch:
        patch.setattr(
            pool.residence(first).habitat,
            "stop",
            AsyncMock(side_effect=HabitatError("stop failed")),
        )
        with pytest.raises(HabitatError, match="stop failed"):
            await pool.stop(pool.residence(first))
        async with pool.enter(incoming, uuid7()) as state:
            assert state.status.phase == "ready"
            assert pool.residence(first).needs_cleanup
            assert pool.status(first).phase == "failed"


async def test_idle_timer_resets_on_reuse_and_stopped_habitat_can_restart(
    pool: HabitatPool, owners: list[InvocationScope]
) -> None:
    pool = HabitatPool(
        name="default",
        config=SbxHabitatConfig(image=IMAGE, idle_timeout=0.01),
        nerve=pool.nerve,
        workspaces=pool.workspaces,
        volumes=pool.volumes,
    )
    scope = owners[0]
    try:
        async with pool.enter(scope, uuid7()) as state:
            pass
        timer = state.idle
        assert timer is not None
        async with pool.nerve.subscribe(UserTopic(scope.user_id)) as events:
            async with pool.enter(scope, uuid7()) as reused:
                assert reused is state
                assert timer.cancelled()
                await asyncio.sleep(0.03)
                assert state.status.phase == "ready"
                assert state.idle is None
                assert held(events) == []
            assert state.idle is not timer
            async with asyncio.timeout(1):
                stopping = (await events.receive()).event
                stopped = (await events.receive()).event
            assert isinstance(stopping, HabitatProgressEvent)
            assert isinstance(stopped, HabitatProgressEvent)
            assert stopping.phase == "stopping"
            assert stopped.phase == "stopped"
        assert not state.needs_cleanup
        async with pool.enter(scope, uuid7()) as restarted:
            assert restarted is state
            assert restarted.status.phase == "ready"
    finally:
        await pool.close()


async def test_starting_habitat_does_not_block_another_user(
    pool: HabitatPool,
    owners: list[InvocationScope],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    active, starting, incoming = owners[:3]
    preparing, release = asyncio.Event(), asyncio.Event()

    async def prepare() -> None:
        preparing.set()
        await release.wait()

    monkeypatch.setattr(pool.residence(starting).habitat, "prepare", prepare)
    async with AsyncExitStack() as stack, asyncio.TaskGroup() as tasks:
        busy = await stack.enter_async_context(pool.enter(active, uuid7()))
        pending = tasks.create_task(
            stack.enter_async_context(pool.enter(starting, uuid7()))
        )
        await preparing.wait()
        try:
            ready = await stack.enter_async_context(pool.enter(incoming, uuid7()))
            assert ready.status.phase == "ready"
            assert busy.status.phase == "ready"
            assert not pending.done()
        finally:
            release.set()
        await pending
