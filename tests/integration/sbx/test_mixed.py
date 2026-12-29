"""Named SRT and sbx habitats coexist, share by owner, and expire independently."""

import asyncio
import importlib
import os
import platform
from contextlib import AsyncExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate.config import OctomateConfig
from octomate.events import HabitatProgressEvent
from octomate.habitat.sbx import SbxHabitat
from octomate.habitat.srt import SrtHabitat
from octomate.nerve import HabitatTopic
from octomate.schemas.habitat import InvocationScope
from tests.integration.sbx import a_home_volume, remove_sandbox


@pytest.mark.timeout(600)
async def test_named_habitats_share_isolate_and_expire(
    pytestconfig: pytest.Config,
    monkeypatch: pytest.MonkeyPatch,
    in_memory_engine: AsyncEngine,
    sbx_cleanup: AsyncExitStack,
) -> None:
    if not pytestconfig.getoption("--srt") or platform.system() != "Darwin":
        pytest.skip("Mixed acceptance requires --sbx --srt on macOS")
    image = os.environ.get("SBX_TEST_IMAGE")
    executable = os.environ.get("SRT_TEST_EXECUTABLE")
    reh = os.environ.get("SRT_TEST_REH")
    if not image or not executable or not reh:
        pytest.fail(
            "Set SBX_TEST_IMAGE, SRT_TEST_EXECUTABLE and SRT_TEST_REH for mixed acceptance"
        )
    application = importlib.import_module("octomate.app")
    config = OctomateConfig.model_validate(
        {
            "habitats": {
                "local-srt": {
                    "type": "srt",
                    "executable": executable,
                    "reh_dir": reh,
                    "idle_timeout": 0.1,
                },
                "shared-sbx": {"type": "sbx", "image": image, "idle_timeout": 0.1},
            },
            "tentacles": {
                "claude": {"type": "claude", "habitat": {"name": "local-srt"}},
                "codex": {"type": "codex", "habitat": {"name": "shared-sbx"}},
                "deepseek": {"type": "deepseek", "habitat": {"name": "shared-sbx"}},
            },
        }
    )
    monkeypatch.setattr(application, "config", config)
    with patch("logfire.configure"), patch("logging.basicConfig"):
        app = application.create_app()
    # SRT's owner socket must fit the macOS Unix socket path limit.
    app.volumes.host_storage.root = Path(
        sbx_cleanup.enter_context(TemporaryDirectory(dir="/private/tmp"))
    )
    codex_pool = app.users.defaults["agents"]["codex"]["habitat"].name
    deepseek_pool = app.users.defaults["agents"]["deepseek"]["habitat"].name
    claude_pool = app.users.defaults["agents"]["claude"]["habitat"].name
    assert codex_pool == deepseek_pool == "shared-sbx"
    assert claude_pool == "local-srt"
    owner = InvocationScope(user_id=uuid7(), conversation_id=uuid7())
    sibling = owner.model_copy(update={"conversation_id": uuid7()})
    other = InvocationScope(user_id=uuid7(), conversation_id=uuid7())
    for scope in (owner, other):
        sandbox = app.habitats.pool(codex_pool).residence(scope).habitat
        assert isinstance(sandbox, SbxHabitat)
        sbx_cleanup.push_async_callback(remove_sandbox, sandbox)
    sbx_cleanup.push_async_callback(app.habitats.close)

    async with (
        app.nerves.events.subscribe(HabitatTopic(owner.user_id)) as owner_events,
        app.nerves.events.subscribe(HabitatTopic(other.user_id)) as other_events,
    ):
        codex_habitat = app.habitats.pool(codex_pool)
        deepseek_habitat = app.habitats.pool(deepseek_pool)
        claude_habitat = app.habitats.pool(claude_pool)
        async with (
            codex_habitat.enter(
                owner,
                uuid7(),
                a_home_volume(codex_habitat, owner),
            ) as first,
            deepseek_habitat.enter(
                sibling,
                uuid7(),
                a_home_volume(deepseek_habitat, sibling),
            ) as shared,
            deepseek_habitat.enter(
                other,
                uuid7(),
                a_home_volume(deepseek_habitat, other),
            ) as separate,
            claude_habitat.enter(
                owner,
                uuid7(),
                a_home_volume(claude_habitat, owner),
            ) as srt,
        ):
            assert first is shared
            assert len(first.invocations) == 2
            assert isinstance(srt.habitat, SrtHabitat)
            assert isinstance(first.habitat, SbxHabitat)
            assert len({first.habitat.id, separate.habitat.id, srt.habitat.id}) == 3
            await asyncio.sleep(0.2)
            assert all(
                state.status.phase == "ready" for state in (first, separate, srt)
            )
            assert all(state.idle is None for state in (first, separate, srt))
            linux, macos = await asyncio.gather(
                first.habitat.run(
                    ["uname", "-s"], workdir=str(first.habitat.mount_path)
                ),
                srt.habitat.run(
                    ["uname", "-s"], workdir=str(srt.habitat.mounts["home"])
                ),
            )
            assert linux.exit_code == macos.exit_code == 0, (linux.stderr, macos.stderr)
            assert linux.stdout.strip() == "Linux"
            assert macos.stdout.strip() == "Darwin"

        async with asyncio.timeout(60):
            for events, remaining in (
                (owner_events, {first.habitat.id, srt.habitat.id}),
                (other_events, {separate.habitat.id}),
            ):
                while remaining:
                    event = (await events.receive()).event
                    assert isinstance(event, HabitatProgressEvent), event
                    if event.phase == "stopped":
                        remaining.discard(event.habitat)
    for state in (first, separate, srt):
        assert state.stopping is not None
        await state.stopping
        assert not state.needs_cleanup
        assert not state.invocations
    assert not srt.habitat.processes
