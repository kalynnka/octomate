"""Opt-in project execution and cross-thread sandbox lifetime."""

import asyncio
import shutil
import signal
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

import httpx2
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.auth import current_user
from octomate.config import BubblewrapHabitatConfig, NativeHabitatConfig, OctomateConfig
from octomate.config.agents import ClaudeCodeConfig, CodexConfig
from octomate.habitat import HabitatError
from octomate.habitat.bubblewrap import BubblewrapHabitat
from octomate.schemas.habitat import InvocationScope
from tests.support.users import a_user, auth_config


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Octomate:
    monkeypatch.chdir(tmp_path)
    return Octomate(
        config=OctomateConfig(
            auth=auth_config(),
            tentacles={"codex": CodexConfig(), "claude": ClaudeCodeConfig()},
            habitats={
                "native": NativeHabitatConfig(),
                "lab": BubblewrapHabitatConfig(idle_timeout=0.01),
            },
        )
    )


def test_project_habitat_cannot_be_an_agent_default() -> None:
    with pytest.raises(ValueError, match="project creation"):
        OctomateConfig(
            tentacles={"codex": CodexConfig(habitat="isolated")},
            habitats={"isolated": BubblewrapHabitatConfig()},
        )


async def test_project_selects_runtime_at_creation(
    host: Octomate, in_memory_engine: AsyncEngine
) -> None:
    owner = await a_user()
    host.dependency_overrides[current_user] = lambda: owner
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=host), base_url="http://test"
    ) as client:
        for invalid in (
            {"habitat": "missing"},
            {"habitat": "native"},
            {"keep_alive": True},
        ):
            response = await client.post(
                "/api/projects", json={"name": "bad", **invalid}
            )
            assert response.status_code == 422
        created = await client.post(
            "/api/projects",
            json={"name": "experiment", "habitat": "lab", "keep_alive": True},
        )
        assert created.status_code == 201, created.text
        project = await host.projects.get(owner.id, name="experiment")
        assert project is not None
        assert project.keep_alive
        assert project.habitat == "lab"
        updated = await client.patch(
            f"/api/projects/{project.id}", json={"habitat": None}
        )
        assert updated.status_code == 422
        default = host.habitats["native"]
        assert host.habitats["lab"].project_agents == ("codex",)
        with pytest.raises(HabitatError, match="cannot use"):
            default.for_projects([project], agent_id="claude")
        assert not host.habitats["lab"].runtimes
        manager = default.for_projects([project], agent_id="codex")
        assert default.for_projects([project]) is manager
        other = await host.projects.create(owner.id, name="other", habitat="lab")
        assert default.for_projects([other]) is not manager
        with pytest.raises(HabitatError, match="only project"):
            default.for_projects([project, other])
        assert default.for_projects([]) is default
        scope = InvocationScope(user_id=owner.id, conversation_id=uuid7())
        manager.residence(scope)
        path = f"/api/habitats/{manager.name}/runtime"
        visitor = await a_user("other")
        host.dependency_overrides[current_user] = lambda: visitor
        assert (await client.delete(path)).status_code == 404
        assert all(
            row["name"] != manager.name
            for row in (await client.get("/api/habitats")).json()
        )
        host.dependency_overrides[current_user] = lambda: owner
        assert (await client.delete(path)).status_code == 200
        await host.habitats["lab"].close()
        with pytest.raises(HabitatError, match="unavailable"):
            default.for_projects([project])


async def test_read_only_scope_hides_runtime(tmp_path: Path) -> None:
    habitat = BubblewrapHabitat(
        config=BubblewrapHabitatConfig(),
        project_id=uuid7(),
        keep_alive=True,
        host_path=tmp_path,
        user_id=uuid7(),
    )
    habitat.runtime = TemporaryDirectory(dir=tmp_path)
    try:
        habitat.root.mkdir(parents=True)
        async with habitat.scope(habitat.root, read_only=True) as scoped:
            args = scoped.launch(habitat.root, {})
            assert "--unshare-all" in args
            assert "--die-with-parent" in args
            assert "--bind" not in args
            assert str(habitat.host_home) not in args
            assert "TMUX_TMPDIR" not in args
        with pytest.raises(HabitatError, match="scope"):
            async with habitat.scope(tmp_path):
                pytest.fail("Outside workspace")
    finally:
        await habitat.stop()


requires_bubblewrap = pytest.mark.skipif(
    sys.platform != "linux" or not shutil.which("bwrap") or not shutil.which("tmux"),
    reason="Linux bubblewrap and tmux required",
)


@requires_bubblewrap
@pytest.mark.parametrize("keep_alive", [False, True])
async def test_project_lifetime_and_isolation(
    host: Octomate, in_memory_engine: AsyncEngine, keep_alive: bool
) -> None:
    owner = await a_user()
    project = await host.projects.create(
        owner.id, name="lab", habitat="lab", keep_alive=keep_alive
    )
    manager = host.habitats["native"].for_projects([project])
    scope = InvocationScope(
        user_id=owner.id, conversation_id=uuid7(), thread_id=uuid7()
    )
    try:
        async with manager.enter(scope, uuid7(), project.volume.value) as residence:
            habitat = residence.habitat
            assert isinstance(habitat, BubblewrapHabitat)
            private_file = project.root.parent / "outside"
            private_file.touch()
            result = await habitat.run(
                ["/usr/bin/test", "!", "-e", str(private_file)],
                workdir=str(project.root),
            )
            assert result.exit_code == 0, result.stderr
            with pytest.raises(HabitatError, match="active runs"):
                await manager.stop(residence, reason="release")
            if keep_alive:
                result = await habitat.run(
                    ["tmux", "new-session", "-d", "-s", "lab", "sleep 30"],
                    workdir=str(project.root),
                )
                assert result.exit_code == 0, result.stderr
        if keep_alive:
            assert residence.idle is None
            assert project.volume.value.storage.uses == 1
            second = InvocationScope(
                user_id=owner.id, conversation_id=uuid7(), thread_id=uuid7()
            )
            async with manager.enter(second, uuid7(), project.volume.value) as reused:
                assert reused is residence
                result = await habitat.run(
                    ["tmux", "has-session", "-t", "lab"], workdir=str(project.root)
                )
                assert result.exit_code == 0, result.stderr
            await manager.stop(residence, reason="release")
        else:
            assert residence.idle is not None
            await asyncio.sleep(0.05)
            if residence.stopping is not None:
                await residence.stopping
            assert residence.status.phase == "stopped"
        assert project.volume.value.storage.uses == 0
        assert habitat.runtime is None
        assert habitat.server is None
    finally:
        await host.habitats["lab"].close()


@requires_bubblewrap
@pytest.mark.parametrize("reason", ["release", "shutdown", "timeout"])
async def test_project_worker_shutdown(
    host: Octomate,
    in_memory_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    reason: Literal["release", "shutdown", "timeout"],
) -> None:
    owner = await a_user()
    project = await host.projects.create(
        owner.id, name="lab", habitat="lab", keep_alive=True
    )
    manager = host.habitats["native"].for_projects([project])
    scope = InvocationScope(user_id=owner.id, conversation_id=uuid7())
    if reason == "timeout":
        monkeypatch.setattr("octomate.habitat.bubblewrap.SHUTDOWN_TIMEOUT", 0.5)
    delay = 30 if reason == "timeout" else 0.1
    (project.root / "worker.py").write_text(
        f"""import signal
import subprocess
import time
from pathlib import Path

def stop(signum, frame):
    Path("stopping").write_text(signal.Signals(signum).name)
    time.sleep({delay})
    Path("stopped").touch()
    raise SystemExit()

signal.signal(signal.SIGTERM, stop)
subprocess.run(["tmux", "wait-for", "-S", "ready"], check=True)
signal.pause()
"""
    )
    try:
        async with manager.enter(scope, uuid7(), project.volume.value) as residence:
            habitat = residence.habitat
            assert isinstance(habitat, BubblewrapHabitat)
            server = habitat.server
            assert server is not None
            result = await habitat.run(
                [
                    "tmux",
                    "new-session",
                    "-d",
                    "-s",
                    "worker",
                    "python3 worker.py; echo done",
                    ";",
                    "wait-for",
                    "ready",
                ],
                workdir=str(project.root),
                timeout=5,
            )
            assert result.exit_code == 0, result.stderr
        if reason == "release":
            await manager.stop(residence, reason="release")
        else:
            await host.habitats["lab"].close()
        assert (project.root / "stopping").read_text() == "SIGTERM"
        assert (project.root / "stopped").exists() is (reason != "timeout")
        assert server.returncode == (-signal.SIGKILL if reason == "timeout" else 0)
        assert habitat.server is None
        assert habitat.runtime is None
        assert project.volume.value.storage.uses == 0
    finally:
        await host.habitats["lab"].close()
