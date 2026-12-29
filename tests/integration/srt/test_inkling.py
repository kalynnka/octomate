"""Inkling approval/resume and workspace boundaries with real SRT, no LLM calls."""

from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic_ai.workspaces import WorkspaceRef
from uuid_utils.compat import uuid7

from octomate.habitat.srt import SrtHabitat
from octomate.managers.invocation import Invocation
from octomate.schemas.conversation import Conversation
from octomate.schemas.volumes import Volume
from octomate.schemas.volumes.storage import HostDirectory
from octomate.schemas.workspaces import Workspace, WorkspaceVolumes
from tentacles.inkling.memory import HabitatMemoryStore
from tentacles.inkling.workspace import HabitatWorkspaceBackend
from tests.habitat.agents.test_inkling import (
    test_approved_project_tools_run_in_the_habitat as test_approved_project_tools_run_in_the_habitat,
)
from tests.integration.srt.test_workspace import tmp_path as tmp_path


@pytest.fixture
async def inkling_habitat(
    habitat: SrtHabitat, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[SrtHabitat]:
    scopes: list[SrtHabitat] = []
    prepare = SrtHabitat.prepare

    async def prepare_scope(self: SrtHabitat, *volumes: Volume) -> None:
        await prepare(self, *volumes)
        scopes.append(self)

    monkeypatch.setattr(SrtHabitat, "path", lambda self, volume: tmp_path / "guest")
    monkeypatch.setattr(SrtHabitat, "prepare", prepare_scope)
    yield habitat
    assert len(scopes) == 2
    assert scopes[0] is not scopes[1]
    for scoped in scopes:
        assert scoped.host_path == (tmp_path / "guest").resolve()
        assert not scoped.processes
        assert scoped.reh.closed
        assert scoped.scratch is not None
        assert not scoped.scratch.exists()
    assert habitat.reh.client is not None
    assert habitat.reh.client.connected


@pytest.mark.parametrize("read_only", [False, True])
async def test_scoped_backend_restricts_files_and_commands(
    habitat: SrtHabitat, tmp_path: Path, read_only: bool
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    peer = tmp_path / "peer"
    peer.mkdir()
    (peer / "secret").write_text("peer-secret")
    (work / "escape").symlink_to(peer, target_is_directory=True)
    thread = uuid7()
    invocation = Invocation(
        id=uuid7(),
        workspace=Workspace(
            WorkspaceVolumes(
                thread_id=thread,
                volume=Volume(owner_id=habitat.user_id, storage=HostDirectory(work)),
            ),
            habitat,
        ),
        conversation=Conversation(thread_id=thread, agent_tentacle_id="inkling"),
    )
    async with habitat.scope(work, read_only=read_only) as scoped:
        backend = HabitatWorkspaceBackend(
            replace(invocation, workspace=replace(invocation.workspace, habitat=scoped))
        )
        assert backend.ref == WorkspaceRef(
            provider="octomate", id=f"{habitat.user_id}/{invocation.volume.id}"
        )
        with pytest.raises(PermissionError):
            await backend.read_bytes(str(peer / "secret"))
        with pytest.raises(PermissionError):
            await backend.write_bytes(str(work / "escape/proof"), b"escape")
        denied = await backend.run(["/bin/cat", str(peer / "secret")])
        assert denied.exit_code != 0
        write = await backend.run("printf proof > proof", shell=True)
        assert (write.exit_code != 0) == read_only
        if read_only:
            with pytest.raises(PermissionError):
                await backend.write_bytes(str(work / "file"), b"proof")
        else:
            await backend.write_bytes(str(work / "file"), b"proof")
            assert await backend.read_bytes(str(work / "file")) == b"proof"
    assert not (peer / "proof").exists()
    assert invocation.habitat is habitat


async def test_memory_uses_owner_habitat_without_widening_project(
    habitat: SrtHabitat, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir()
    home.mkdir(exist_ok=True)
    thread = uuid7()
    volume = Volume(owner_id=habitat.user_id, storage=HostDirectory(home))
    invocation = Invocation(
        id=uuid7(),
        workspace=Workspace(
            WorkspaceVolumes(
                thread_id=thread,
                volume=Volume(owner_id=habitat.user_id, storage=HostDirectory(work)),
                home=volume,
            ),
            habitat,
        ),
        conversation=Conversation(thread_id=thread, agent_tentacle_id="inkling"),
    )
    memory = HabitatMemoryStore(
        str(habitat.path(volume) / ".inkling/memory"),
        HabitatWorkspaceBackend(invocation),
        volume.storage.lock,
    )
    async with habitat.scope(work) as scoped:
        await memory.write("main/MEMORY.md", "durable note", expected_version=None)
        saved = await memory.read("main/MEMORY.md", max_chars=100)
        assert saved is not None
        assert saved.content == "durable note"
        project = HabitatWorkspaceBackend(
            replace(
                invocation,
                workspace=Workspace(
                    replace(invocation.workspace.storage, home=None), scoped
                ),
            )
        )
        with pytest.raises(PermissionError):
            await project.read_bytes(str(home / ".inkling/memory/main/MEMORY.md"))
