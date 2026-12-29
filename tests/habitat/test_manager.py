from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path, PurePosixPath
from typing import ClassVar, Unpack
from unittest.mock import AsyncMock

import anyio
import pytest
from anyio.abc import ByteStream
from anyio.lowlevel import checkpoint
from octomate_protocol.config import HabitatType
from pydantic_ai.workspaces import CommandResult
from uuid_utils.compat import uuid7

import octomate.habitat.sbx.base as sbx_module
from octomate.config.habitat import NativeHabitatConfig, SbxHabitatConfig
from octomate.events import HabitatFailedEvent, HabitatProgressEvent
from octomate.habitat import ManagedHabitat, NativeHabitat
from octomate.habitat.base import RehPaths
from octomate.habitat.sbx import SbxHabitat, SbxOptions
from octomate.managers.habitat import HabitatError, HabitatManager, HabitatPool
from octomate.nerve import HabitatTopic, Nerve, UserTopic
from octomate.schemas.habitat import InvocationScope
from octomate.schemas.volumes import Volume
from octomate.schemas.volumes.storage import HostDirectory
from tests.habitat.test_contracts import IMAGE
from tests.support.managers import a_workspace_manager
from tests.support.nerve import held


@pytest.fixture
def scope() -> InvocationScope:
    return InvocationScope(user_id=uuid7(), conversation_id=uuid7())


@pytest.fixture
def pool(monkeypatch: pytest.MonkeyPatch, scope: InvocationScope) -> HabitatPool:
    workspaces = a_workspace_manager()
    pool = HabitatPool(
        name="default",
        config=SbxHabitatConfig(image=IMAGE, idle_timeout=0.01),
        nerve=Nerve(),
        workspaces=workspaces,
        volumes=workspaces.volumes,
    )
    pool.residence(scope).habitat.mounts["home"] = PurePosixPath(
        "/volumes/profiles/sbx"
    )
    monkeypatch.setattr(SbxHabitat, "preflight", AsyncMock())
    monkeypatch.setattr(
        SbxHabitat,
        "resident",
        AsyncMock(side_effect=AssertionError("acquisition must not launch an agent")),
    )
    names: set[str] = set()
    mounts: dict[str, str] = {}

    async def command(*args: str, **options: Unpack[SbxOptions]) -> bytes:
        if args[0] == "create":
            assert "name" in options
            names.add(options["name"])
            for mount in options["mount"]:
                source, target = mount.rsplit(":", 1)
                mounts[target] = source
        if args[0] == "inspect":
            return json.dumps({"mounts": mounts}).encode()
        if args[0] == "exec":
            assert args[2] == "printenv"
            config = pool.config
            assert isinstance(config, SbxHabitatConfig)
            internet_access = str(config.internet_access).lower()
            root = pool.workspaces.root(scope.user_id)
            return (
                f"{scope.user_id}\n{hashlib.sha256(str(root).encode()).hexdigest()}\n/volumes\n{pool.residence(scope).habitat.mounts['home']}\n{IMAGE}\n"
                f"2\n2048\n{internet_access}\n"
                + json.dumps(sorted(set(config.denied_domains)), separators=(",", ":"))
                + "\n"
            ).encode()
        return "\n".join(sorted(names)).encode() if args[0] == "ls" else b""

    monkeypatch.setattr(SbxHabitat, "control", AsyncMock(side_effect=command))
    return pool


async def test_file_habitat_selection_checks_volume_visibility_before_starting(
    pool: HabitatPool,
    scope: InvocationScope,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = HabitatManager(
        config={"native": NativeHabitatConfig()},
        nerve=pool.nerve,
        workspaces=pool.workspaces,
        volumes=pool.volumes,
    )
    native = manager.pool("native")
    manager.pools = {"default": pool, "native": native}
    shared_path = pool.workspaces.root(scope.user_id) / "project"
    shared_path.mkdir(parents=True)
    shared = Volume(owner_id=scope.user_id, storage=HostDirectory(shared_path))
    outside = Volume(owner_id=scope.user_id, storage=HostDirectory(tmp_path))
    home = Volume(
        owner_id=scope.user_id,
        usage="sbx",
        storage=HostDirectory(pool.workspaces.root(scope.user_id) / "profiles/sbx"),
    )
    home.path.mkdir(parents=True)
    monkeypatch.setattr(pool.volumes, "slot", AsyncMock(return_value=home))
    monkeypatch.setattr(pool.residence(scope).habitat, "prepare", AsyncMock())
    monkeypatch.setattr(pool.residence(scope).habitat, "stop", AsyncMock())
    try:
        async with manager.open_volume(shared) as selected:
            assert selected is pool.residence(scope).habitat
        assert scope.user_id not in native.residences
        async with manager.open_volume(outside) as selected:
            assert isinstance(selected, NativeHabitat)
        manager.pools.pop("native")
        with pytest.raises(HabitatError, match="No habitat"):
            async with manager.open_volume(outside):
                pytest.fail("Unmountable volume opened a habitat")
        manager.pools["native"] = native
        with pytest.raises(PermissionError):
            async with manager.open_volume(shared.model_copy(update={"usage": "sbx"})):
                pytest.fail("Profile volume was opened for file delivery")
    finally:
        await manager.close()


async def test_pool_acquire_returns_dedicated_habitat_instances(
    pool: HabitatPool, scope: InvocationScope
) -> None:
    residence = pool.residence(scope)
    try:
        async with (
            pool.acquire(
                invocation_id=uuid7(),
                owner_id=scope.user_id,
                mode="hosted",
                conversation_id=scope.conversation_id,
            ) as hosted,
            pool.acquire(
                invocation_id=uuid7(),
                owner_id=scope.user_id,
                mode="workspace",
                conversation_id=scope.conversation_id,
            ) as workspace,
        ):
            assert isinstance(hosted, SbxHabitat)
            assert isinstance(workspace, SbxHabitat)
            assert hosted is not workspace
            assert hosted is not residence.habitat
            assert hosted.id == workspace.id == residence.habitat.id
            assert hosted.mode == "hosted"
            assert workspace.mode == "workspace"
            assert len(residence.invocations) == 2
        native = HabitatPool(
            name="native",
            config=NativeHabitatConfig(),
            nerve=pool.nerve,
            workspaces=pool.workspaces,
            volumes=pool.volumes,
        )
        async with native.acquire(
            invocation_id=uuid7(),
            owner_id=None,
            mode="native",
        ) as unregistered:
            assert isinstance(unregistered, NativeHabitat)
            assert unregistered.mode == "native"
            assert not native.residences
    finally:
        await pool.close()


async def test_concurrent_acquisitions_share_one_vm_and_keep_peer_alive(
    pool: HabitatPool, scope: InvocationScope
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    async def peer() -> None:
        async with pool.enter(scope, uuid7()):
            entered.set()
            await release.wait()

    task = asyncio.create_task(peer())
    await entered.wait()
    async with pool.nerve.subscribe(UserTopic(scope.user_id)) as events:
        async with pool.enter(scope, uuid7()) as state:
            assert len(state.invocations) == 2
            assert state.status.phase == "ready"
        await pool.stop(pool.residence(scope))
        assert state.needs_cleanup
        assert held(events) == []
    release.set()
    await task
    await pool.close()
    assert pool.status(scope).phase == "stopped"
    assert not state.needs_cleanup
    assert not pool.nerve.subscribers
    resident = SbxHabitat.resident
    assert isinstance(resident, AsyncMock)
    resident.assert_not_called()


async def test_a_conversation_is_residenced_while_inside(
    pool: HabitatPool, scope: InvocationScope
) -> None:
    manager = HabitatManager(
        config={},
        nerve=pool.nerve,
        workspaces=pool.workspaces,
        volumes=pool.volumes,
    )
    manager.pools["default"] = pool
    assert not manager.residenced(scope.user_id, scope.conversation_id)
    async with pool.enter(scope, uuid7()):
        async with pool.enter(scope, uuid7()):
            assert manager.residenced(scope.user_id, scope.conversation_id)
        # One of the two has left; the conversation is still inside.
        assert manager.residenced(scope.user_id, scope.conversation_id)
        assert not manager.residenced(scope.user_id, uuid7())
        assert not manager.residenced(uuid7(), scope.conversation_id)
    assert not manager.residenced(scope.user_id, scope.conversation_id)
    assert not pool.residence(scope).conversations
    await manager.close()


async def test_cancelled_prepare_stops_runtime_without_launching_an_agent(
    pool: HabitatPool, scope: InvocationScope, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting = asyncio.Event()
    runtime_prepare = pool.residence(scope).habitat.prepare

    async def prepare() -> None:
        await runtime_prepare()
        waiting.set()
        await asyncio.Future[None]()

    async def acquire() -> None:
        async with pool.enter(scope, uuid7()):
            pytest.fail("habitat became ready before startup completed")

    monkeypatch.setattr(pool.residence(scope).habitat, "prepare", prepare)
    task = asyncio.create_task(acquire())
    await waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not pool.residence(scope).needs_cleanup
    assert pool.status(scope).phase == "failed"
    assert not pool.nerve.subscribers
    command = SbxHabitat.control
    assert isinstance(command, AsyncMock)
    command.assert_any_await("stop", pool.residence(scope).habitat.id)


async def test_cancel_scope_during_prepare_finishes_cleanup(
    pool: HabitatPool, scope: InvocationScope, monkeypatch: pytest.MonkeyPatch
) -> None:
    residence = pool.residence(scope)
    runtime_prepare = residence.habitat.prepare
    runtime_stop = residence.habitat.stop
    stopped = asyncio.Event()

    async def prepare() -> None:
        await runtime_prepare()
        cancellation.cancel()
        await checkpoint()

    async def stop() -> None:
        await checkpoint()
        await runtime_stop()
        stopped.set()

    monkeypatch.setattr(residence.habitat, "prepare", prepare)
    monkeypatch.setattr(residence.habitat, "stop", stop)
    try:
        with anyio.CancelScope() as cancellation:
            async with pool.enter(scope, uuid7()):
                pytest.fail("cancelled preparation entered the habitat")
        assert cancellation.cancelled_caught
        assert stopped.is_set()
        assert not residence.needs_cleanup
        assert not residence.invocations
        assert residence.status.phase == "failed"

        monkeypatch.setattr(residence.habitat, "prepare", runtime_prepare)
        async with pool.enter(scope, uuid7()):
            assert residence.status.phase == "ready"
    finally:
        await pool.close()


@pytest.mark.parametrize(
    ("denied_domains", "deny_network"),
    [
        ([], []),
        (["blocked.example:443"], ["blocked.example:443"]),
        (["[::1]", "[::1]:443"], ["::1/128", "[::1]:443"]),
    ],
)
@pytest.mark.parametrize("internet_access", [True, False])
@pytest.mark.parametrize("home", ["/volumes/profiles/sbx", "/volumes/profiles/agent"])
async def test_create_mounts_only_shared_owner_directories(
    pool: HabitatPool,
    scope: InvocationScope,
    internet_access: bool,
    denied_domains: list[str],
    deny_network: list[str],
    home: str,
) -> None:
    config = SbxHabitatConfig(
        image=IMAGE,
        idle_timeout=0.01,
        internet_access=internet_access,
        denied_domains=denied_domains,
    )
    pool = HabitatPool(
        name="default",
        config=config,
        nerve=pool.nerve,
        workspaces=pool.workspaces,
        volumes=pool.volumes,
    )
    habitat = pool.residence(scope).habitat
    assert isinstance(habitat, SbxHabitat)
    habitat.mounts["home"] = PurePosixPath(home)
    async with (
        pool.nerve.subscribe(UserTopic(scope.user_id)) as events,
        pool.nerve.subscribe(HabitatTopic(scope.user_id)) as lifecycle,
    ):
        async with pool.enter(scope, uuid7()):
            observations = held(events)
            assert held(lifecycle) == observations
            phases: list[str] = []
            for impulse in observations:
                assert isinstance(impulse.event, HabitatProgressEvent)
                phases.append(impulse.event.phase)
            assert phases == ["preparing", "ready"]
        await pool.close()
    command = SbxHabitat.control
    assert isinstance(command, AsyncMock)
    create = next(c for c in command.await_args_list if c.args[0] == "create")
    assert create.args[0] == "create"
    assert (Path(create.args[1]) / "spec.yaml").is_file()
    root = pool.workspaces.root(scope.user_id)
    assert create.args[2:] == ()
    assert root.is_dir()
    mounts = create.kwargs["mount"]
    assert f"{root}:/volumes" not in mounts
    assert f"{root}/projects:/volumes/projects" in mounts
    assert f"{root}/tmp:/volumes/tmp" in mounts
    assert f"{root}/profiles/sbx:{home}" in mounts
    assert len(mounts) == 6
    assert not any(call.args[0] == "mount" for call in command.await_args_list)
    assert create.kwargs["kit_arg"] == [
        f"user_id={scope.user_id}",
        f"storage_id={hashlib.sha256(str(root).encode()).hexdigest()}",
        "mount_path=/volumes",
        f"home={home}",
        f"image={IMAGE}",
        "cpus=2",
        "memory_mib=2048",
        f"internet_access={str(internet_access).lower()}",
        f"denied_domains={json.dumps(denied_domains, separators=(',', ':'))}",
    ]
    assert create.kwargs["deny_network"] == (
        deny_network if internet_access else ["**"]
    )
    assert create.kwargs["skills"] == "off"
    assert not {"template", "cpus", "memory", "env", "kit"}.intersection(create.kwargs)
    assert not {"volume", "workspace"}.intersection(create.kwargs)
    assert not {"rm", "prune", "reset"}.intersection(
        c.args[0] for c in command.await_args_list
    )


async def test_manager_uses_the_habitat_base_class(
    pool: HabitatPool, scope: InvocationScope, tmp_path: Path
) -> None:
    calls: list[str] = []

    class OtherHabitat(ManagedHabitat):
        type: ClassVar[HabitatType] = "srt"

        def __init__(self) -> None:
            config = pool.config
            super().__init__(
                config=config,
                mode=config.modes[0],
                user_id=scope.user_id,
                host_path=tmp_path,
                protected_paths=frozenset(),
            )

        @property
        def id(self) -> str:
            return "another-runtime"

        @property
        def core_url(self) -> str:
            return "http://core:8000"

        def path(self, volume: Volume) -> Path:
            return volume.path

        @property
        def idle_timeout(self) -> float:
            return 0.01

        async def start_runtime(self) -> None:
            calls.append("start")

        @property
        def reh_directory(self) -> PurePosixPath:
            return PurePosixPath("/runtime")

        async def prepare_reh(self, stack: AsyncExitStack) -> RehPaths:
            pytest.fail("acquisition must not start REH")

        @asynccontextmanager
        async def bootstrap(
            self, *command: str, workdir: str, env: dict[str, str] | None = None
        ) -> AsyncGenerator[ByteStream]:
            pytest.fail("acquisition must not launch an agent")
            yield AsyncMock(spec=ByteStream)

        async def stop(self) -> None:
            calls.append("stop")

        async def remove(self) -> None:
            calls.append("remove")

    state = pool.residence(scope)
    other = OtherHabitat()
    state.habitat = other
    assert other.host_home == tmp_path / "profiles" / "srt"
    profile = Volume(
        owner_id=scope.user_id,
        usage=other.type,
        storage=HostDirectory(other.host_home),
        protected_paths=[".agent/auth.json"],
    )
    assert other.mount_key(profile) == "home"
    await pool.protect_home(state, profile)
    assert other.protected_paths == {PurePosixPath(".agent/auth.json")}
    async with pool.enter(scope, uuid7()):
        assert state.status.phase == "ready"
        assert pool.status(scope).habitat == "another-runtime"
    await pool.stop(state, reason="release")
    await pool.close()
    assert calls == ["start", "stop", "remove"]
    command = SbxHabitat.control
    assert isinstance(command, AsyncMock)
    command.assert_not_called()


async def test_reuse_does_not_create_or_replace_a_habitat(
    pool: HabitatPool, scope: InvocationScope
) -> None:
    command = SbxHabitat.control
    assert isinstance(command, AsyncMock)
    await pool.residence(scope).habitat.prepare()
    assert not any(
        c.args[0] == "exec" and c.args[2] == "printenv" for c in command.await_args_list
    )
    command.reset_mock()
    async with pool.enter(scope, uuid7()):
        pass
    await pool.close()
    assert "create" not in [c.args[0] for c in command.await_args_list]
    assert "exec" in [c.args[0] for c in command.await_args_list]


@pytest.mark.parametrize("whole_owner", [True, False])
async def test_legacy_owner_mount_is_rejected_before_guest_execution(
    pool: HabitatPool, scope: InvocationScope, whole_owner: bool
) -> None:
    command = SbxHabitat.control
    assert isinstance(command, AsyncMock)
    sandbox = pool.residence(scope).habitat
    assert isinstance(sandbox, SbxHabitat)
    legacy = (
        {"/volumes": str(sandbox.host_path)}
        if whole_owner
        else sandbox.host_mounts(PurePosixPath("/volumes/home"))
    )
    command.side_effect = [
        sandbox.id.encode(),
        json.dumps({"mounts": legacy}).encode(),
        b"",
    ]
    with pytest.raises(HabitatError, match="mounts differ"):
        async with pool.enter(scope, uuid7()):
            pytest.fail("Legacy VM was reused")
    assert [call.args[0] for call in command.await_args_list] == ["ls", "inspect", "ls"]


@pytest.mark.parametrize("source", ["profiles/sbx", "projects"])
async def test_sbx_refuses_a_symlink_in_a_mount(
    pool: HabitatPool, scope: InvocationScope, source: str
) -> None:
    root = pool.workspaces.root(scope.user_id)
    path = root / source
    path.parent.mkdir(parents=True)
    path.symlink_to(root / "home")
    with pytest.raises(HabitatError, match="symlinks"):
        async with pool.enter(scope, uuid7()):
            pytest.fail("Shared mount followed a symlink")


@pytest.mark.parametrize("field", [None, *range(9)])
async def test_configuration_mismatch_stops_runtime_without_replacing_it(
    pool: HabitatPool, scope: InvocationScope, field: int | None
) -> None:
    command = SbxHabitat.control
    assert isinstance(command, AsyncMock)
    metadata = [
        str(scope.user_id).encode(),
        hashlib.sha256(str(pool.workspaces.root(scope.user_id)).encode())
        .hexdigest()
        .encode(),
        b"/volumes",
        b"/volumes/profiles/sbx",
        IMAGE.encode(),
        b"2",
        b"2048",
        b"true",
        b"[]",
    ]
    if field is not None:
        metadata[field] = b"mismatch"

    async def existing(*args: str, **options: Unpack[SbxOptions]) -> bytes:
        if args[0] == "ls":
            return pool.residence(scope).habitat.id.encode() + b"\n"
        if args[0] == "inspect":
            habitat = pool.residence(scope).habitat
            assert isinstance(habitat, SbxHabitat)
            return json.dumps(
                {"mounts": habitat.host_mounts(PurePosixPath("/volumes/profiles/sbx"))}
            ).encode()
        if args[0] == "exec" and field is None:
            raise HabitatError("sbx exec failed (exit 1)")
        return b"\n".join(metadata)

    command.side_effect = existing
    reason = "Cannot verify" if field is None else "settings differ"
    with pytest.raises(HabitatError, match=reason):
        async with pool.enter(scope, uuid7()):
            pytest.fail("mismatched habitat was accepted")
    assert isinstance(pool.status(scope), HabitatFailedEvent)
    assert not pool.residence(scope).needs_cleanup
    assert "create" not in [c.args[0] for c in command.await_args_list]
    command.assert_any_await("stop", pool.residence(scope).habitat.id)
    await pool.close()


async def test_idle_stop_runs_only_after_last_reference(
    pool: HabitatPool, scope: InvocationScope
) -> None:
    async with pool.nerve.subscribe(UserTopic(scope.user_id)) as events:
        async with pool.enter(scope, uuid7()):
            held(events)
            assert pool.residence(scope).idle is None
        async with asyncio.timeout(1):
            event = (await events.receive()).event
            assert isinstance(event, HabitatProgressEvent)
            assert event.phase == "stopping"
            event = (await events.receive()).event
            assert isinstance(event, HabitatProgressEvent)
            assert event.phase == "stopped"
    assert not pool.residence(scope).needs_cleanup
    await pool.close()


async def test_failed_stop_keeps_cleanup_pending(
    pool: HabitatPool, scope: InvocationScope
) -> None:
    async with pool.enter(scope, uuid7()):
        pass
    command = SbxHabitat.control
    assert isinstance(command, AsyncMock)
    normal = command.side_effect
    command.side_effect = HabitatError("stop failed")
    with pytest.raises(HabitatError, match="stop failed"):
        await pool.stop(pool.residence(scope))
    assert pool.residence(scope).needs_cleanup
    assert isinstance(pool.status(scope), HabitatFailedEvent)
    command.side_effect = normal
    await pool.close()
    assert not pool.residence(scope).needs_cleanup


async def test_cancelled_acquisition_does_not_cancel_an_existing_peer(
    pool: HabitatPool, scope: InvocationScope
) -> None:
    async with pool.enter(scope, uuid7()) as state:
        entered = asyncio.Event()

        async def cancelled() -> None:
            async with pool.enter(scope, uuid7()):
                entered.set()
                await asyncio.Future[None]()

        task = asyncio.create_task(cancelled())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(state.invocations) == 1
        assert state.status.phase == "ready"
    await pool.close()


@pytest.mark.parametrize("with_peer", [False, True])
async def test_cancel_scope_during_release_waits_for_the_lock(
    pool: HabitatPool, scope: InvocationScope, with_peer: bool
) -> None:
    residence = pool.residence(scope)
    invocation_id, peer_id = uuid7(), uuid7()
    entered, locked, leaving = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def cancelled() -> None:
        with anyio.CancelScope() as cancellation:
            async with pool.enter(scope, invocation_id):
                entered.set()
                await locked.wait()
                cancellation.cancel()
                try:
                    await checkpoint()
                finally:
                    leaving.set()
        assert cancellation.cancelled_caught

    async def hold_lock() -> None:
        await entered.wait()
        async with residence.lock:
            locked.set()
            await leaving.wait()

    try:
        async with AsyncExitStack() as peers:
            if with_peer:
                await peers.enter_async_context(pool.enter(scope, peer_id))
            await asyncio.gather(cancelled(), hold_lock())
            assert residence.invocations == ({peer_id} if with_peer else set())
            assert residence.status.phase == "ready"
            if with_peer:
                assert residence.idle is None
                await pool.stop(residence)
                assert residence.status.phase == "ready"
            else:
                assert residence.idle is not None
    finally:
        await pool.close()


async def test_first_acquisitions_race_without_creating_two_vms(
    pool: HabitatPool, scope: InvocationScope, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting, ready, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    entered: asyncio.Queue[None] = asyncio.Queue()
    prepare = AsyncMock(wraps=pool.residence(scope).habitat.prepare)

    async def preparing() -> None:
        waiting.set()
        await ready.wait()
        await prepare()

    async def run() -> None:
        async with pool.enter(scope, uuid7()):
            await entered.put(None)
            await release.wait()

    monkeypatch.setattr(pool.residence(scope).habitat, "prepare", preparing)
    first = asyncio.create_task(run())
    await waiting.wait()
    second = asyncio.create_task(run())
    ready.set()
    await entered.get()
    await entered.get()
    command = SbxHabitat.control
    assert isinstance(command, AsyncMock)
    assert sum(c.args[0] == "create" for c in command.await_args_list) == 1
    prepare.assert_awaited_once()
    release.set()
    await asyncio.gather(first, second)
    await pool.close()


def sbx_replies(version: str, forwarding: str = "false") -> AsyncMock:
    replies = {"version": version, "settings": f"{forwarding}\n"}
    return AsyncMock(side_effect=lambda *args: replies[args[0]].encode())


@pytest.mark.parametrize(
    ("system", "machine", "version", "forwarding", "error"),
    [
        ("Darwin", "arm64", "0.51.0", "false", None),
        ("Darwin", "x86_64", "0.51.0", "false", "Apple Silicon"),
        ("Windows", "AMD64", "0.51.0", "false", "macOS and Linux"),
        ("Darwin", "arm64", "0.49.0", "false", "pinned sbx release"),
        ("Darwin", "arm64", "0.51.0", "true", "SSH agent forwarding"),
    ],
)
@pytest.mark.parametrize("prefix", ["Client Version: v", "sbx version v"])
async def test_preflight_checks_host_cli_version_and_ssh_forwarding(
    monkeypatch: pytest.MonkeyPatch,
    system: str,
    machine: str,
    version: str,
    forwarding: str,
    error: str | None,
    prefix: str,
) -> None:
    habitat = SbxHabitat(
        mode="hosted",
        config=SbxHabitatConfig(image=IMAGE),
        user_id=uuid7(),
        host_path=Path("root"),
        mounts={
            "home": PurePosixPath("root/config"),
            "environments": None,
            "attachments": None,
            "working": {},
        },
    )
    monkeypatch.setattr(sbx_module.platform, "system", lambda: system)
    monkeypatch.setattr(sbx_module.platform, "machine", lambda: machine)
    monkeypatch.setattr(sbx_module.platform, "mac_ver", lambda: ("14.1", (), ""))
    monkeypatch.setattr(
        habitat, "control", sbx_replies(f"{prefix}{version} build\n", forwarding)
    )
    if error is None:
        await habitat.preflight()
    else:
        with pytest.raises(HabitatError, match=error):
            await habitat.preflight()


@pytest.mark.parametrize(
    ("distribution", "release", "machine", "kvm", "error"),
    [
        ("ubuntu", "24.04", "x86_64", True, None),
        ("ubuntu", "24.04", "aarch64", True, None),
        ("ubuntu", "22.04", "x86_64", True, "Ubuntu 24.04"),
        ("debian", "12", "x86_64", True, "Ubuntu 24.04"),
        ("ubuntu", "24.04", "x86_64", False, "accessible KVM"),
        ("ubuntu", "24.04", "riscv64", True, "accessible KVM"),
    ],
)
async def test_linux_preflight_requires_supported_host_and_accessible_kvm(
    monkeypatch: pytest.MonkeyPatch,
    distribution: str,
    release: str,
    machine: str,
    kvm: bool,
    error: str | None,
) -> None:
    habitat = SbxHabitat(
        mode="hosted",
        config=SbxHabitatConfig(image=IMAGE),
        user_id=uuid7(),
        host_path=Path("root"),
        mounts={
            "home": PurePosixPath("root/config"),
            "environments": None,
            "attachments": None,
            "working": {},
        },
    )
    monkeypatch.setattr(sbx_module.platform, "system", lambda: "Linux")
    monkeypatch.setattr(sbx_module.platform, "machine", lambda: machine)
    monkeypatch.setattr(
        sbx_module.platform,
        "freedesktop_os_release",
        lambda: {"ID": distribution, "VERSION_ID": release},
    )
    monkeypatch.setattr(sbx_module.os, "access", lambda path, mode: kvm)
    monkeypatch.setattr(
        habitat, "control", sbx_replies("Client Version: v0.51.0 build\n")
    )
    if error is None:
        await habitat.preflight()
    else:
        with pytest.raises(HabitatError, match=error):
            await habitat.preflight()


async def test_prepare_includes_new_volumes_when_reusing_a_habitat(
    pool: HabitatPool, scope: InvocationScope, monkeypatch: pytest.MonkeyPatch
) -> None:
    residence = pool.residence(scope)
    habitat = residence.habitat
    first = Volume(
        owner_id=scope.user_id, storage=HostDirectory(habitat.host_path / "first")
    )
    second = Volume(
        owner_id=scope.user_id, storage=HostDirectory(habitat.host_path / "second")
    )
    prepare = AsyncMock(wraps=habitat.prepare)
    run = AsyncMock(return_value=CommandResult(stdout="", stderr="", exit_code=0))
    monkeypatch.setattr(habitat, "prepare", prepare)
    monkeypatch.setattr(habitat, "run", run)
    try:
        async with pool.enter(scope, uuid7(), first):
            prepare.assert_awaited_once_with(first)
            run.assert_awaited_once()
            async with pool.enter(scope, uuid7(), second) as reused:
                assert reused is residence
                assert prepare.await_count == 2
                assert run.await_count == 2
                assert residence.status.phase == "ready"
        command = SbxHabitat.control
        assert isinstance(command, AsyncMock)
        assert sum(call.args[0] == "create" for call in command.await_args_list) == 1
    finally:
        await pool.close()


async def test_reused_habitat_preparation_failure_keeps_peer_invocations(
    pool: HabitatPool, scope: InvocationScope, monkeypatch: pytest.MonkeyPatch
) -> None:
    residence = pool.residence(scope)
    volume = Volume(
        owner_id=scope.user_id,
        storage=HostDirectory(residence.habitat.host_path / "blocked"),
    )
    monkeypatch.setattr(
        residence.habitat,
        "run",
        AsyncMock(
            return_value=CommandResult(
                stdout="", stderr="read-only volume", exit_code=1
            )
        ),
    )
    peer = uuid7()
    try:
        async with pool.enter(scope, peer):
            with pytest.raises(OSError, match="read-only volume"):
                async with pool.enter(scope, uuid7(), volume):
                    pytest.fail("An unprepared invocation was dispatched")
            assert residence.invocations == {peer}
            assert residence.conversations[scope.conversation_id] == 1
            assert residence.status.phase == "ready"
        assert residence.idle is not None
    finally:
        await pool.close()
