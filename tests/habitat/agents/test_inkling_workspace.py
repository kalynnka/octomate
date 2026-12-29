"""Workspace conformance over the wire codec, plus real stdio lifecycle checks."""

import asyncio
import os
import shutil
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock

import anyio
import pytest
from pydantic_ai.workspaces import (
    LocalWorkspaceBackend,
    Workspace,
    WorkspaceBackend,
    WorkspaceOutputLimitError,
    WorkspaceRef,
    WorkspaceTimeoutError,
    WorkspaceUnavailableError,
)
from pydantic_ai.workspaces.conformance import WorkspaceBackendSuite
from uuid_utils.compat import uuid7

from octomate.config.habitat import SbxHabitatConfig
from octomate.habitat.reh.client import RehClient, RehError
from octomate.habitat.sbx import SbxHabitat
from octomate.managers.invocation import Invocation
from octomate.schemas.conversation import Conversation
from octomate.schemas.volumes import Volume
from octomate.schemas.volumes.storage import HostDirectory
from octomate.schemas.workspaces import Workspace as VolumeWorkspace
from octomate.schemas.workspaces import WorkspaceVolumes
from tentacles.inkling.workspace import HabitatWorkspaceBackend
from tests.habitat.test_contracts import IMAGE


@pytest.fixture
async def invocation(
    tmp_path: Path, command_client: RehClient, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[Invocation]:
    owner = uuid7()
    thread = uuid7()
    root = tmp_path / "workspace"
    root.mkdir()
    volume = Volume(owner_id=owner, storage=HostDirectory(root))
    prepared = Invocation(
        id=uuid7(),
        workspace=VolumeWorkspace(
            WorkspaceVolumes(thread_id=thread, volume=volume),
            SbxHabitat(
                mode="workspace",
                config=SbxHabitatConfig(image=IMAGE),
                user_id=owner,
                host_path=tmp_path,
                mounts={
                    "home": PurePosixPath(tmp_path),
                    "environments": None,
                    "attachments": None,
                    "tmp": None,
                    "working": {},
                },
            ),
        ),
        conversation=Conversation(thread_id=thread, agent_tentacle_id="inkling"),
    )

    monkeypatch.setattr(
        SbxHabitat, "path", lambda self, volume: PurePosixPath(volume.path)
    )
    monkeypatch.setattr(SbxHabitat, "workspace_backend", LocalWorkspaceBackend)
    monkeypatch.setattr(SbxHabitat, "rpc", AsyncMock(return_value=command_client))
    try:
        yield prepared
    finally:
        await prepared.habitat.resources.aclose()


@pytest.fixture
def backend(invocation: Invocation) -> HabitatWorkspaceBackend:
    return HabitatWorkspaceBackend(invocation)


class TestWorkspace(WorkspaceBackendSuite):
    @pytest.fixture
    def backend(
        self, invocation: Invocation, tmp_path: Path
    ) -> HabitatWorkspaceBackend:
        backend = HabitatWorkspaceBackend(invocation)
        # macOS has setsid(2) but no setsid command for the detached-process rule.
        path = backend.env.get("PATH", os.defpath)
        if not shutil.which("setsid", path=path):
            setsid = tmp_path / "setsid"
            setsid.write_text(
                f"#!{sys.executable}\n"
                "import os, sys\n"
                "os.setsid()\n"
                "os.execvp(sys.argv[1], sys.argv[1:])\n"
            )
            setsid.chmod(0o755)
            backend.env["PATH"] = f"{tmp_path}{os.pathsep}{path}"
        return backend

    @pytest.fixture
    def anyio_backend(self) -> str:
        return "asyncio"

    @pytest.fixture
    def fresh_backend(
        self, invocation: Invocation
    ) -> Callable[[], HabitatWorkspaceBackend]:
        return lambda: HabitatWorkspaceBackend(invocation)

    @pytest.fixture
    def attach_backend(
        self, invocation: Invocation
    ) -> Callable[[WorkspaceRef], WorkspaceBackend]:
        return lambda ref: HabitatWorkspaceBackend(invocation, ref=ref)

    @pytest.fixture
    def destroy_environment(
        self, tmp_path: Path
    ) -> Callable[[WorkspaceBackend], Awaitable[None]]:
        async def destroy(backend: WorkspaceBackend) -> None:
            root = anyio.Path(tmp_path / "workspace")
            assert await backend.working_dir() == str(root)
            await root.rename(tmp_path / "unmounted")

        return destroy

    async def test_concurrent_first_use_shares_one_environment(
        self, fresh_backend: Callable[[], WorkspaceBackend] | None
    ) -> None:
        """Core assigns the authorized volume reference before the first I/O."""
        assert fresh_backend is not None
        backend = fresh_backend()
        ref = backend.ref
        assert isinstance(ref, WorkspaceRef)
        workspace = Workspace(backend)
        paths = [f"concurrent-{uuid7()}" for _ in range(5)]
        async with asyncio.TaskGroup() as group:
            for path in paths:
                group.create_task(workspace.write_bytes(path, path.encode()))

        for path in paths:
            assert await workspace.read_bytes(path) == path.encode()
            assert backend.ref == ref


class TestWorkspaceUnit:
    @pytest.fixture
    def command_client(self) -> AsyncMock:
        return AsyncMock(spec=RehClient)

    def test_reference_rejects_other_workspaces(
        self, backend: HabitatWorkspaceBackend, invocation: Invocation
    ) -> None:
        attached = HabitatWorkspaceBackend(invocation, ref=backend.ref)
        assert attached.ref == backend.ref
        with pytest.raises(ValueError, match="authorized invocation"):
            HabitatWorkspaceBackend(
                invocation, ref=WorkspaceRef(provider="octomate", id=str(uuid7()))
            )

    async def test_rpc_failure_keeps_its_cause(
        self, backend: HabitatWorkspaceBackend, command_client: RehClient
    ) -> None:
        failure = RehError("remote connection failed")
        command_client.call = AsyncMock(side_effect=failure)
        with pytest.raises(WorkspaceUnavailableError) as caught:
            await backend.run(["pwd"])
        assert caught.value.__cause__ is failure


async def test_timeout_retains_output(backend: HabitatWorkspaceBackend) -> None:
    with pytest.raises(WorkspaceTimeoutError) as failure:
        await backend.run(
            "printf before; printf problem >&2; sleep 30", shell=True, timeout=0.2
        )
    assert failure.value.stdout == "before"
    assert failure.value.stderr == "problem"


async def test_asyncio_cancel_reaps_guest_command(
    backend: HabitatWorkspaceBackend,
) -> None:
    pid_file = Path(backend.cwd) / "command.pid"
    task = asyncio.create_task(
        backend.run("echo $$ > command.pid; exec sleep 30", shell=True)
    )
    try:
        with anyio.fail_after(10):
            # A separate process writes this file; it cannot signal an asyncio event.
            while not pid_file.exists():  # noqa: ASYNC110
                await asyncio.sleep(0.02)
        pid = int(pid_file.read_text())
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


async def test_concurrent_commands_and_binary_file(
    backend: HabitatWorkspaceBackend,
) -> None:
    results = await asyncio.gather(
        *(backend.run(["printf", str(index)]) for index in range(3))
    )
    assert [result.stdout for result in results] == ["0", "1", "2"]
    workspace = Workspace(backend)
    path = f"{backend.cwd}/binary"
    content = bytes(range(256)) * 1024
    await workspace.write_bytes(path, content)
    assert await workspace.read_bytes(path) == content


async def test_output_limit_preserves_partial_output(
    backend: HabitatWorkspaceBackend,
) -> None:
    with pytest.raises(WorkspaceOutputLimitError) as failure:
        await backend.run(
            ["python", "-c", "import sys; sys.stdout.write('x' * (11 * 1024 * 1024))"]
        )
    assert failure.value.limit == 10 * 1024 * 1024
    assert failure.value.stdout.startswith("x")


async def test_environment_is_scoped_and_overridable(
    backend: HabitatWorkspaceBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WORKSPACE_CORE_SECRET", "must-not-leak")
    backend.env = {"WORKSPACE_SETTING": "base", "WORKSPACE_KEPT": "kept"}
    result = await backend.run(
        'printf "%s/%s/%s" "$WORKSPACE_SETTING" "$WORKSPACE_KEPT" "${WORKSPACE_CORE_SECRET-unset}"',
        shell=True,
        env={"WORKSPACE_SETTING": "override"},
    )
    assert result.stdout == "override/kept/unset"
