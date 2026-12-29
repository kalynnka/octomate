import asyncio
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import Any, Literal
from unittest.mock import AsyncMock, Mock

import anyio
import pytest
from pydantic_ai.models.test import TestModel
from pydantic_ai.workspaces import CommandResult
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config.acp import AcpAgentConfig, AcpProvider
from octomate.config.agents import CodexConfig
from octomate.config.base import OctomateConfig
from octomate.config.habitat import SbxHabitatConfig, SrtHabitatConfig
from octomate.habitat import HabitatError, NativeHabitat
from octomate.habitat.base import Habitat
from octomate.habitat.sbx import SbxHabitat
from octomate.habitat.srt import SrtHabitat
from octomate.managers.invocation import Interruption, Invocation
from octomate.schemas.conversation import Conversation
from octomate.schemas.thread import ThreadKey
from octomate.schemas.user import HabitatPreferences
from octomate.schemas.volumes import UnregisteredProjectError, Volume
from octomate.schemas.volumes.storage import HostDirectory
from octomate.schemas.workspaces import Workspace, WorkspaceVolumes
from octomate.tentacles.acp.base import AcpAgentTentacle
from octomate.tentacles.agent import AgentTentacle
from octomate.types.model import ModelCatalog, ModelMeta
from octomate.types.volumes import HabitatUsage
from tentacles.codex import CodexTentacle
from tentacles.inkling import InklingTentacle
from tests.support.agents import FakeAgent, inkling_config
from tests.support.invocations import prepare_mounts
from tests.support.managers import a_project, a_registry, a_thread, a_workspace_manager
from tests.support.users import a_user


def test_shared_runtime_settings_do_not_include_other_workspaces_projects(
    tmp_path: Path,
) -> None:
    owner = uuid7()
    volumes = [
        Volume(owner_id=owner, storage=HostDirectory(tmp_path / name))
        for name in ("first", "first-extra", "second", "second-extra")
    ]
    habitat = NativeHabitat(
        mode="native",
        mounts={
            "home": PurePosixPath("/guest/home"),
            "environments": PurePosixPath("/guest/environments"),
            "attachments": PurePosixPath("/guest/attachments"),
            "tmp": None,
            "working": {
                volume.id: PurePosixPath("/guest") / volume.path.name
                for volume in volumes
            },
        },
    )
    for primary, additional in (volumes[:2], volumes[2:]):
        thread_id = uuid7()
        invocation = Invocation(
            id=uuid7(),
            conversation=Conversation(thread_id=thread_id, agent_tentacle_id="test"),
            workspace=Workspace(
                WorkspaceVolumes(
                    thread_id=thread_id,
                    volume=primary,
                    additional_volumes=[additional],
                    attachments=Volume(
                        owner_id=owner,
                        usage="attachments",
                        storage=HostDirectory(tmp_path / "attachments"),
                    ),
                ),
                habitat,
            ),
        )
        assert invocation.attachments == PurePosixPath("/guest/attachments") / str(
            thread_id
        )
        assert invocation.additional_dirs == [habitat.path(additional)]
        assert habitat.writable_dirs == [PurePosixPath("/guest/environments")]
        assert invocation.cwd == habitat.path(primary)
        assert invocation.home == PurePosixPath("/guest/home")
        assert invocation.writable_dirs == [
            habitat.path(additional),
            PurePosixPath("/guest/environments"),
            PurePosixPath("/guest/attachments") / str(thread_id),
        ]
        assert habitat.environment == {
            "HOME": "/guest/home",
            "OCTOMATE_ENVIRONMENTS_DIR": str(habitat.mounts["environments"]),
            "UV_CACHE_DIR": "/guest/environments/uv",
            "npm_config_cache": "/guest/environments/npm",
            "npm_config_store_dir": "/guest/environments/pnpm",
        }


async def test_named_habitats_share_profiles_only_within_a_provider(
    tmp_path: Path, in_memory_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await a_user()
    app = Octomate()
    app.volumes.host_storage.root = tmp_path
    async with app.http_client:
        srt_home = await app.volumes.slot(owner.id, "srt")
        sbx_home = await app.volumes.slot(owner.id, "sbx")
        assert srt_home.id != sbx_home.id
        root = app.volumes.owner_root(owner.id)
        assert srt_home.path == root / "profiles/srt"
        assert sbx_home.path == root / "profiles/sbx"
        srt = SrtHabitat(
            mode="workspace",
            name="srt",
            user_id=owner.id,
            host_path=root,
            config=SrtHabitatConfig(reh_dir=Path("/runtime")),
        )
        sbx = SbxHabitat(
            mode="hosted",
            name="sbx",
            user_id=owner.id,
            host_path=root,
            config=SbxHabitatConfig(image="sandbox@sha256:" + "a" * 64),
        )
        monkeypatch.setattr(srt, "start", AsyncMock())
        monkeypatch.setattr(sbx, "start", AsyncMock())
        await srt.prepare(srt_home)
        await sbx.prepare(sbx_home)
        assert srt.mounts["home"] == srt_home.path
        assert sbx.mounts["home"] == PurePosixPath("/volumes/profiles/sbx")
        mounts = sbx.host_mounts(PurePosixPath("/volumes/profiles/sbx"))
        assert mounts["/volumes/profiles/sbx"] == str(sbx_home.path)
        assert mounts["/volumes/tmp"] == str(root / "tmp")
        assert root / "tmp" in srt.storage_roots
        assert str(srt_home.path) not in mounts.values()
        assert str(root / "profiles") not in mounts.values()
        sbx.name = "srt"
        await sbx.prepare(sbx_home)
        assert sbx.host_home == sbx_home.path
        native = NativeHabitat(mode="native", host_path=root)
        native_home = await app.volumes.slot(owner.id, "native")
        for habitat, foreign in (
            (native, srt_home),
            (native, sbx_home),
            (srt, native_home),
            (srt, sbx_home),
            (sbx, native_home),
            (sbx, srt_home),
        ):
            with pytest.raises(HabitatError, match="another habitat provider"):
                habitat.path(foreign)
            with pytest.raises(HabitatError, match="another habitat provider"):
                await habitat.prepare(foreign)


@pytest.mark.parametrize("provider", ["native", "srt", "sbx"])
async def test_providers_share_home_environments_and_project_mount_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider: HabitatUsage,
) -> None:
    owner_id = uuid7()
    home = Volume(
        owner_id=owner_id,
        usage=provider,
        storage=HostDirectory(tmp_path / "profiles" / provider),
    )
    environments = Volume(
        owner_id=owner_id,
        usage="environments",
        storage=HostDirectory(tmp_path / "environments"),
    )
    tmp = Volume(
        owner_id=owner_id, usage="tmp", storage=HostDirectory(tmp_path / "tmp")
    )
    projects = [
        Volume(
            owner_id=owner_id,
            storage=HostDirectory(tmp_path / name),
        )
        for name in ("primary", "additional")
    ]
    chat = Volume(owner_id=owner_id, storage=HostDirectory(tmp_path / "chat"))
    habitat: Habitat
    if provider == "native":
        habitat = NativeHabitat(mode="native")
    elif provider == "srt":
        habitat = SrtHabitat(
            mode="workspace",
            config=SrtHabitatConfig(reh_dir=Path("/runtime")),
            user_id=owner_id,
            host_path=tmp_path,
        )
    else:
        habitat = SbxHabitat(
            mode="hosted",
            config=SbxHabitatConfig(image="sandbox@sha256:" + "a" * 64),
            user_id=owner_id,
            host_path=tmp_path,
        )

    root = PurePosixPath("/volumes") if provider == "sbx" else tmp_path

    expected_home = root / "profiles" / provider

    async def start() -> None:
        assert habitat.mounts["home"] == expected_home
        assert habitat.mounts["environments"] == root / "environments"

    monkeypatch.setattr(habitat, "start", start)
    if provider == "sbx":
        monkeypatch.setattr(
            habitat,
            "run",
            AsyncMock(
                side_effect=lambda command, **kwargs: CommandResult(
                    stdout=command[4],
                    stderr="",
                    exit_code=0,
                )
            ),
        )
    else:
        monkeypatch.setattr(habitat, "run", NativeHabitat(mode="native").run)
    async with AsyncExitStack() as resources:
        for volume in (home, environments, tmp, *projects, chat):
            await resources.enter_async_context(volume())
        await habitat.prepare(home, environments, tmp, *projects, chat)
        assert habitat.mounts["tmp"] == root / "tmp"
        thread_id = uuid7()
        workspace = Workspace(
            WorkspaceVolumes(thread_id=thread_id, volume=chat, tmp=tmp), habitat
        )
        path = root / "tmp" / str(thread_id) / "result.txt"
        source = workspace.reference(str(path))
        assert source.volume_id == tmp.id
        assert source.relative_path == PurePosixPath(str(thread_id), "result.txt")
        assert workspace.mounts[tmp.id].resolve(source.relative_path) == path
        assert habitat.environment["OCTOMATE_ENVIRONMENTS_DIR"] == str(
            root / "environments"
        )
        assert habitat.mounts["home"] == expected_home
        assert habitat.mounts["environments"] == root / "environments"
        assert set(habitat.mounts["working"]) == {
            volume.id for volume in (*projects, chat)
        }
        assert habitat.path(home) == expected_home
        for volume in (environments, *projects, chat):
            assert habitat.path(volume) == root / volume.path.name
        await habitat.prepare(home, environments, projects[0])
        assert habitat.path(projects[1]) == root / projects[1].path.name


@pytest.mark.parametrize("registered", [False, True])
async def test_native_invocation_borrows_the_owners_chat_workspace(
    in_memory_engine: AsyncEngine, registered: bool
) -> None:
    owner_id = (await a_user()).id if registered else None
    thread_id = await a_thread()
    workspaces = a_workspace_manager()
    habitat: Habitat = NativeHabitat(mode="native")
    await habitat.prepare()
    async with workspaces.open(thread_id, None, owner_id) as workspace:
        invocation = Invocation(
            id=uuid7(),
            conversation=Conversation(thread_id=thread_id, agent_tentacle_id="inkling"),
            workspace=Workspace(workspace, habitat),
        )
        assert invocation.owner_id == owner_id
        assert invocation.thread_id == thread_id
        assert invocation.volume.storage is workspaces.volumes.host_storage.get(
            workspace.path
        )
        assert invocation.workspace.storage.path.is_dir()
        assert invocation.habitat is habitat
        assert invocation.cwd == workspace.path
        assert isinstance(invocation.cwd, Path)

    await habitat.stop()
    assert invocation is not None
    assert not invocation.workspace.storage.path.exists()


async def test_a_registered_owners_environments_outlive_their_chat_workspace(
    in_memory_engine: AsyncEngine,
) -> None:
    owner = await a_user()
    workspaces = a_workspace_manager()
    habitat = NativeHabitat(mode="native")
    async with workspaces.open(await a_thread(), None, owner.id) as workspace:
        await habitat.prepare(*workspace.volumes)
        assert workspace.thread_id is not None
        invocation = Invocation(
            id=uuid7(),
            conversation=Conversation(
                thread_id=workspace.thread_id, agent_tentacle_id="inkling"
            ),
            workspace=Workspace(workspace, habitat),
        )
        volume = workspace.environments
        assert volume is not None
        environments = volume.path
        home = workspace.home
        assert home is not None
        assert home.usage == "native"
        assert home.path == workspaces.volumes.owner_root(owner.id) / "profiles/native"
        assert environments.is_dir()
        assert invocation.habitat.environment == {
            "HOME": str(invocation.home),
            "OCTOMATE_ENVIRONMENTS_DIR": str(habitat.mounts["environments"]),
            "UV_CACHE_DIR": str(environments / "uv"),
            "npm_config_cache": str(environments / "npm"),
            "npm_config_store_dir": str(environments / "pnpm"),
        }

    assert not workspace.path.exists()
    assert environments.is_dir()
    async with workspaces.open(await a_thread("later"), None, owner.id) as later:
        kept = later.environments
        assert kept is not None
        assert kept.path == environments


async def test_an_unregistered_workspace_has_no_environments(
    in_memory_engine: AsyncEngine,
) -> None:
    workspaces = a_workspace_manager()
    async with workspaces.open(await a_thread(), None, None) as workspace:
        assert workspace.thread_id is not None
        invocation = Invocation(
            id=uuid7(),
            conversation=Conversation(
                thread_id=workspace.thread_id, agent_tentacle_id="inkling"
            ),
            workspace=Workspace(workspace, NativeHabitat(mode="native")),
        )
        assert workspace.volumes == [workspace.volume]
        assert invocation.habitat.environment == {}


async def test_native_invocation_keeps_the_project_workspace_owner(
    in_memory_engine: AsyncEngine, tmp_path: Path
) -> None:
    owner = await a_user()
    root = tmp_path / "project"
    root.mkdir()
    project = a_project(root, owner_id=owner.id)
    workspaces = a_workspace_manager(projects=await a_registry(project))
    async with workspaces.open(await a_thread(), project, owner.id) as workspace:
        assert workspace.thread_id is not None
        invocation = Invocation(
            id=uuid7(),
            conversation=Conversation(
                thread_id=workspace.thread_id, agent_tentacle_id="inkling"
            ),
            workspace=Workspace(workspace, NativeHabitat(mode="native")),
        )
        assert isinstance(workspace.volume, Volume)
        assert invocation.owner_id == workspace.volume.owner_id == owner.id
        assert invocation.thread_id == workspace.thread_id
        assert workspace.volume.thread_id is None
        assert invocation.cwd == workspace.path


async def test_invocation_borrows_the_habitat_without_managing_its_lifetime(
    in_memory_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await a_user()
    workspaces = a_workspace_manager()
    habitat = SbxHabitat(
        mode="hosted",
        config=SbxHabitatConfig(image="sandbox@sha256:" + "a" * 64),
        user_id=owner.id,
        host_path=workspaces.volumes.owner_root(owner.id),
        mounts={
            "home": PurePosixPath("/volumes/profiles/sbx"),
            "environments": PurePosixPath("/volumes/environments"),
            "attachments": None,
            "tmp": None,
            "working": {},
        },
    )
    prepare = AsyncMock()
    stop = AsyncMock()
    monkeypatch.setattr(habitat, "prepare", prepare)
    monkeypatch.setattr(habitat, "stop", stop)
    run = AsyncMock(return_value=CommandResult(stdout="", stderr="", exit_code=0))
    monkeypatch.setattr(habitat, "run", run)
    async with workspaces.open(
        await a_thread(), None, owner.id, habitat=habitat.type
    ) as workspace:
        await habitat.prepare(*workspace.volumes)
        assert isinstance(workspace.volume, Volume)
        assert workspace.thread_id is not None
        invocation = Invocation(
            id=uuid7(),
            conversation=Conversation(
                thread_id=workspace.thread_id, agent_tentacle_id="inkling"
            ),
            workspace=Workspace(workspace, habitat),
        )
        assert invocation.habitat is habitat
        assert isinstance(workspace.volume, Volume)
        assert invocation.cwd == PurePosixPath("/volumes/tree") / workspace.path.name
        # A sandbox is another machine: its agents keep their configuration in
        # the owner's volume, where the kit puts their credential file.
        root = PurePosixPath("/volumes")
        assert habitat.mounts["home"] == root / "profiles/sbx"
        assert invocation.habitat.environment == {
            "HOME": str(invocation.home),
            "OCTOMATE_ENVIRONMENTS_DIR": str(root / "environments"),
            "UV_CACHE_DIR": str(root / "environments" / "uv"),
            "npm_config_cache": str(root / "environments" / "npm"),
            "npm_config_store_dir": str(root / "environments" / "pnpm"),
        }
        foreign = Volume(owner_id=uuid7(), storage=HostDirectory(workspace.path))
        with pytest.raises(HabitatError, match="owner's own volumes"):
            habitat.path(foreign)

    prepare.assert_awaited_once_with(*workspace.volumes)
    stop.assert_not_called()


async def test_project_native_cwd_is_known_before_materialization(
    in_memory_engine: AsyncEngine, tmp_path: Path
) -> None:
    owner = await a_user()
    project = a_project(tmp_path / "project", owner_id=owner.id)
    volume = Volume(
        storage=HostDirectory(Path("storage") / str(uuid7())),
        owner_id=owner.id,
        usage="tree",
        thread_id=await a_thread(),
    )
    storage = volume.storage
    assert volume.thread_id is not None
    invocation = Invocation(
        id=uuid7(),
        conversation=Conversation(
            thread_id=volume.thread_id, agent_tentacle_id="inkling"
        ),
        workspace=Workspace(
            WorkspaceVolumes(
                thread_id=volume.thread_id,
                project=project,
                volume=volume,
            ),
            NativeHabitat(mode="native"),
        ),
    )
    assert invocation.volume.storage is storage
    assert invocation.cwd == volume.storage.path
    assert not storage.path.exists()


@pytest.mark.parametrize("registered", [False, True])
async def test_workspace_rejects_an_unregistered_or_different_habitat_owner(
    in_memory_engine: AsyncEngine, registered: bool
) -> None:
    owner_id = (await a_user()).id if registered else None
    workspaces = a_workspace_manager()
    habitat = SbxHabitat(
        mode="hosted",
        config=SbxHabitatConfig(image="sandbox@sha256:" + "a" * 64),
        user_id=uuid7(),
        host_path=workspaces.volumes.owner_root(uuid7()),
        mounts={
            "home": PurePosixPath(workspaces.volumes.owner_root(uuid7()) / "home"),
            "environments": None,
            "attachments": None,
            "tmp": None,
            "working": {},
        },
    )
    workspace = await workspaces.resolve(await a_thread(), None, owner_id)
    if registered:
        with pytest.raises(PermissionError, match="owners do not match"):
            Workspace(workspace, habitat)
    else:
        with pytest.raises(ValueError, match="registered user"):
            Workspace(workspace, habitat)


@pytest.mark.parametrize("registered", [False, True])
async def test_core_prepares_and_releases_native_chat(
    in_memory_engine: AsyncEngine, registered: bool
) -> None:
    app = Octomate()
    owner_id = (await a_user()).id if registered else None
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id="im",
            chat_type="thread",
            chat_id="room",
            channel_thread_id="turn",
        )
    )
    conversation = Conversation(thread_id=thread.id, agent_tentacle_id="inkling")
    async with app.invocations.invoke(
        FakeAgent(id=conversation.agent_tentacle_id, octomate=app),
        preferences={"habitat": HabitatPreferences(name="native", mode="native")},
        owner_id=owner_id,
        thread=thread,
        conversation=conversation,
    ) as invocation:
        assert invocation.owner_id == owner_id
        assert invocation.thread_id == thread.id
        assert invocation.conversation is conversation
        assert isinstance(invocation.habitat, NativeHabitat)
        assert invocation.workspace.habitat is invocation.habitat
        assert invocation.volume.id in invocation.habitat.mounts["working"]
        assert invocation.cwd == invocation.workspace.storage.path
        assert invocation.workspace.storage.path.is_dir()
        if registered:
            assert invocation.home is not None
            assert await anyio.Path(invocation.home).is_dir()
            assert invocation.workspace.storage.tmp is not None
            mount = invocation.workspace.mounts[invocation.workspace.storage.tmp.id]
            assert await anyio.Path(mount.root).is_dir()
            assert invocation.tool_environment["TMPDIR"] == str(mount.root)
            assert mount.root in invocation.writable_dirs
            assert mount.root.parent not in invocation.writable_dirs
            assert mount.root not in invocation.additional_dirs
            assert "TMPDIR" not in invocation.environment
        else:
            assert invocation.workspace.storage.tmp is None
            assert invocation.tool_environment == {}
            assert invocation.habitat.environment == {}
    assert invocation is not None
    assert not invocation.workspace.storage.path.exists()


async def test_temporary_files_share_owner_storage_and_stay_with_their_thread(
    in_memory_engine: AsyncEngine, tmp_path: Path
) -> None:
    app = Octomate()
    app.volumes.host_storage.root = tmp_path
    owner = await a_user()
    first = await app.threads.ensure(
        ThreadKey(channel_tentacle_id="im", chat_type="dm", chat_id="first"),
        owner_id=owner.id,
    )
    second = await app.threads.ensure(
        ThreadKey(channel_tentacle_id="im", chat_type="dm", chat_id="second"),
        owner_id=owner.id,
    )
    async with (
        app.workspaces.connect("native", first, owner.id) as left,
        app.workspaces.connect("native", second, owner.id) as right,
    ):
        assert left.storage.tmp is not None
        assert right.storage.tmp is not None
        assert left.storage.tmp.id == right.storage.tmp.id
        assert left.storage.tmp.thread_id is None
        assert left.storage.tmp.path == app.volumes.owner_root(owner.id) / "tmp"
        first_file = Path(left.mounts[left.storage.tmp.id].root) / "result.txt"
        second_file = Path(right.mounts[right.storage.tmp.id].root) / "result.txt"
        first_file.write_text("one")
        second_file.write_text("two")
        source = left.reference(str(first_file))
        assert source.relative_path == PurePosixPath(str(first.id), "result.txt")
        assert source.volume_id == left.storage.tmp.id
        with pytest.raises(PermissionError):
            right.reference(str(first_file))
        with pytest.raises(PermissionError):
            right.mounts[right.storage.tmp.id].resolve(source.relative_path)
        with pytest.raises(PermissionError):
            right.reference(str(second_file.parent / ".." / source.relative_path))
        link = second_file.with_name("link")
        link.symlink_to(first_file)
        with pytest.raises(PermissionError):
            async with right.open_file(right.reference(str(link))):
                pytest.fail("A symlink must not expose another thread's files")
    async with app.workspaces.connect("native", first, owner.id) as reopened:
        async with reopened.open_file(source) as attachment:
            assert b"".join([chunk async for chunk in attachment.chunks]) == b"one"
    assert second_file.read_text() == "two"
    other = await app.volumes.slot((await a_user("other")).id, "tmp")
    assert other.id != source.volume_id
    assert other.path != left.storage.tmp.path


@pytest.mark.parametrize(
    ("registered", "project_thread"), [(False, False), (True, False), (True, True)]
)
async def test_core_uses_the_workspace_volume_lifecycle(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
    registered: bool,
    project_thread: bool,
) -> None:
    app = Octomate()
    owner_id = (await a_user()).id if registered else None
    project = None
    if project_thread:
        root = tmp_path / "project"
        root.mkdir()
        (root / "source.txt").write_text("project contents")
        assert owner_id is not None
        project = a_project(root, owner_id=owner_id)
        app.workspaces.projects = await a_registry(project)
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id="im",
            chat_type="thread",
            chat_id="room",
            channel_thread_id="turn",
        ),
        project=project,
        owner_id=owner_id,
    )
    async with app.invocations.invoke(
        FakeAgent(id="inkling", octomate=app),
        preferences={"habitat": HabitatPreferences(name="native", mode="native")},
        owner_id=owner_id,
        thread=thread,
        conversation=Conversation(thread_id=thread.id, agent_tentacle_id="inkling"),
    ) as invocation:
        assert invocation.owner_id == owner_id
        assert invocation.workspace.storage.path.is_dir()
        assert invocation.volume.storage is app.volumes.host_storage.get(
            invocation.workspace.storage.path
        )
        if project_thread:
            assert (
                invocation.workspace.storage.path / "source.txt"
            ).read_text() == "project contents"
        (invocation.workspace.storage.path / "work.txt").write_text("turn contents")

    assert invocation.volume.storage.uses == 0
    if project_thread:
        assert isinstance(invocation.volume, Volume)
        assert (
            invocation.workspace.storage.path / "work.txt"
        ).read_text() == "turn contents"
    else:
        assert not invocation.workspace.storage.path.exists()


async def test_disabled_mode_is_rejected_before_creating_a_residence(
    in_memory_engine: AsyncEngine,
) -> None:
    app = Octomate()
    owner = await a_user()
    thread = await app.threads.ensure(
        ThreadKey(channel_tentacle_id="im", chat_type="dm", chat_id="alice"),
        owner_id=owner.id,
    )
    app.habitats.pools["native"] = replace(
        app.habitats.pool("native"),
        config=SrtHabitatConfig(reh_dir=Path("/runtime"), modes=("workspace",)),
    )
    with pytest.raises(HabitatError, match="does not enable mode 'hosted'"):
        async with app.invocations.invoke(
            FakeAgent(id="codex", octomate=app),
            preferences={"habitat": HabitatPreferences(name="native", mode="hosted")},
            owner_id=owner.id,
            thread=thread,
            conversation=Conversation(thread_id=thread.id, agent_tentacle_id="codex"),
        ):
            pytest.fail("A disabled mode must not start")
    assert not app.habitats.pool("native").residences


async def test_failed_volume_preparation_does_not_start_native_habitat(
    in_memory_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = Octomate()
    owner = await a_user()
    thread = await app.threads.ensure(
        ThreadKey(channel_tentacle_id="im", chat_type="dm", chat_id="alice"),
        owner_id=owner.id,
    )
    stop = AsyncMock()
    monkeypatch.setattr(NativeHabitat, "stop", stop)
    monkeypatch.setattr(
        app.workspaces, "resolve", AsyncMock(side_effect=RuntimeError("storage failed"))
    )

    with pytest.raises(RuntimeError, match="storage failed"):
        async with app.invocations.invoke(
            FakeAgent(id="inkling", octomate=app),
            preferences={"habitat": HabitatPreferences(name="native", mode="native")},
            owner_id=owner.id,
            thread=thread,
            conversation=Conversation(thread_id=thread.id, agent_tentacle_id="inkling"),
        ):
            pytest.fail("An invocation with failed preparation must not start")

    stop.assert_not_awaited()
    assert not app.habitats.pool("native").residences
    assert not app.volumes.owner_root(owner.id).exists()


async def test_core_and_workspace_contexts_share_the_same_storage(
    in_memory_engine: AsyncEngine,
) -> None:
    app = Octomate()
    owner = await a_user()
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id="im",
            chat_type="thread",
            chat_id="room",
            channel_thread_id="turn",
        )
    )
    async with app.invocations.invoke(
        FakeAgent(id="inkling", octomate=app),
        preferences={"habitat": HabitatPreferences(name="native", mode="native")},
        owner_id=owner.id,
        thread=thread,
        conversation=Conversation(thread_id=thread.id, agent_tentacle_id="inkling"),
    ) as invocation:
        (invocation.workspace.storage.path / "work").write_text("retained")
        async with app.workspaces.open(thread.id, None, owner.id) as workspace:
            assert (
                app.volumes.host_storage.get(workspace.path)
                is invocation.volume.storage
            )
            assert invocation.volume.storage.uses == 2
            assert (workspace.path / "work").read_text() == "retained"
        assert invocation.volume.storage.uses == 1
        assert invocation.workspace.storage.path.exists()
    assert invocation.volume.storage.uses == 0
    assert invocation is not None
    assert not invocation.workspace.storage.path.exists()


async def test_codex_uses_the_selected_catalog_before_acquiring_a_runtime(
    in_memory_engine: AsyncEngine,
) -> None:
    app = Octomate(
        config=OctomateConfig.model_validate(
            {
                "providers": {
                    name: {
                        "type": "openai",
                        "api_key": "synthetic",
                        "models": {
                            "pro:v2": {"efforts": [level], "default_effort": level}
                        }
                        if level
                        else {},
                    }
                    for name, level in (
                        ("work", "high"),
                        ("lab", "low"),
                        ("shared", None),
                    )
                }
            }
        )
    )
    agent = app.connect(CodexTentacle(app, config=CodexConfig(), deps=app.managers))
    app.providers.register_models(
        agent.id,
        ModelCatalog(
            {"host:other": ModelMeta(efforts=("medium",), default_effort="medium")},
            "host:other",
        ),
    )
    app.invocations.register(agent)
    owner = await a_user()
    await app.users.update_preferences(
        owner.id, {"agents": {agent.id: {"provider": "work"}}}
    )
    saved = await app.invocations.resolve(agent, owner.id)
    assert saved["model"] == "work:pro:v2"
    assert saved["efforts"] == {"work:pro:v2": "high"}
    prepared = await app.invocations.prepare(
        owner.id, app.agents, {agent.id: {"provider": "lab"}}
    )
    choice = prepared.agents[agent.id]
    assert not isinstance(choice, str)
    assert choice["model"] == "lab:pro:v2"
    assert choice["efforts"] == {"lab:pro:v2": "low"}
    assert not app.providers.providers
    app.providers.configured_models["lab"] = ModelCatalog(
        {"lab:basic": ModelMeta()}, "lab:basic", requires_model=True, namespace="lab"
    )
    thread = await app.threads.ensure(
        ThreadKey(channel_tentacle_id="test", chat_type="dm", chat_id="room"),
        owner_id=owner.id,
    )
    conversation = Conversation(thread_id=thread.id, agent_tentacle_id=agent.id)
    async with app.invocations.invoke(
        agent,
        preferences=choice,
        catalog=prepared.catalogs[agent.id],
        effort="low",
        owner_id=owner.id,
        thread=thread,
        conversation=conversation,
    ) as invocation:
        assert invocation.provider is app.providers.providers["lab"]
        assert (invocation.model, invocation.effort) == ("pro:v2", "low")
    choice["efforts"].clear()
    assert await app.invocations.resolve(agent, owner.id) == saved
    back = await app.invocations.resolve(
        agent, owner.id, overrides={agent.id: {"provider": "shared"}}
    )
    assert "model" not in back
    assert back["efforts"] == {"host:other": "medium"}
    assert agent.catalog.default_model == "host:other"
    switched = await app.invocations.resolve(
        agent, owner.id, overrides={agent.id: {"provider": "lab"}}
    )
    assert switched["model"] == "lab:basic"
    assert "efforts" not in switched

    await app.users.update_preferences(
        owner.id, {"agents": {agent.id: {"provider": "work", "model": "lab:pro:v2"}}}
    )
    rejected = await app.invocations.prepare(
        owner.id, app.agents, {agent.id: {"provider": "lab"}}
    )
    assert "no longer serves model 'lab:pro:v2'" in str(rejected.agents[agent.id])


async def test_overlapping_invocations_keep_their_own_provider(
    in_memory_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = Octomate(
        config=OctomateConfig.model_validate(
            {
                "providers": [
                    {"name": name, "type": "openai", "api_key": f"synthetic-{name}"}
                    for name in ("first", "second")
                ]
            }
        )
    )
    runtime_model = TestModel()
    agent = app.connect(
        FakeAgent(
            octomate=app, injected_models={"test": runtime_model, "opus": "runtime-b"}
        )
    )
    owner = await a_user()
    build = Mock(wraps=app.providers.build_provider)
    monkeypatch.setattr(app.providers, "build_provider", build)
    async with AsyncExitStack() as runs:
        active = []
        for name, model, effort in (
            ("first", "test", "low"),
            ("second", "opus", "high"),
        ):
            thread = await app.threads.ensure(
                ThreadKey(channel_tentacle_id="test", chat_type="dm", chat_id=name),
                owner_id=owner.id,
            )
            await app.users.update_preferences(
                owner.id,
                {
                    "agents": {
                        agent.id: {
                            "provider": name,
                            "model": model,
                            "efforts": {model: effort},
                        }
                    }
                },
            )
            control = Interruption()
            preferences = await app.invocations.resolve(agent, owner.id)
            assert build.call_count == len(active)
            invocation = await runs.enter_async_context(
                app.invocations.invoke(
                    agent,
                    preferences=preferences,
                    owner_id=owner.id,
                    interruption=control,
                    thread=thread,
                    conversation=Conversation(
                        thread_id=thread.id, agent_tentacle_id=agent.id
                    ),
                )
            )
            assert invocation.interruption is control
            active.append(invocation)
        first, second = active
        assert first.provider is app.providers.providers["first"]
        assert second.provider is app.providers.providers["second"]
        assert first.provider is not second.provider
        assert first.model is runtime_model
        assert first.effort == "low"
        assert (second.model, second.effort) == ("runtime-b", "high")
        assert build.call_count == 2
        assert "provider=" not in repr(first)


async def test_core_isolates_two_owners_in_a_shared_thread(
    in_memory_engine: AsyncEngine,
) -> None:
    app = Octomate()
    alice, bob = await a_user("alice"), await a_user("bob")
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id="im",
            chat_type="thread",
            chat_id="room",
            channel_thread_id="turn",
        )
    )
    conversation = Conversation(thread_id=thread.id, agent_tentacle_id="inkling")
    async with (
        app.invocations.invoke(
            FakeAgent(id=conversation.agent_tentacle_id, octomate=app),
            preferences={"habitat": HabitatPreferences(name="native", mode="native")},
            owner_id=alice.id,
            thread=thread,
            conversation=conversation,
        ) as first,
        app.invocations.invoke(
            FakeAgent(id=conversation.agent_tentacle_id, octomate=app),
            preferences={"habitat": HabitatPreferences(name="native", mode="native")},
            owner_id=bob.id,
            thread=thread,
            conversation=conversation,
        ) as second,
    ):
        assert first.id != second.id
        assert first.workspace.storage.path != second.workspace.storage.path
        (first.workspace.storage.path / "alice.txt").write_text("private work")
        assert not (second.workspace.storage.path / "alice.txt").exists()
    assert not first.workspace.storage.path.exists()
    assert not second.workspace.storage.path.exists()


@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
async def test_core_releases_chat_on_failure_and_cancellation(
    in_memory_engine: AsyncEngine, error: type[BaseException]
) -> None:
    app = Octomate()
    thread = await app.threads.ensure(
        ThreadKey(channel_tentacle_id="im", chat_type="thread", chat_id="alice")
    )
    invocation: Invocation | None = None
    with pytest.raises(error):
        async with app.invocations.invoke(
            FakeAgent(id="inkling", octomate=app),
            preferences={"habitat": HabitatPreferences(name="native", mode="native")},
            owner_id=None,
            thread=thread,
            conversation=Conversation(thread_id=thread.id, agent_tentacle_id="inkling"),
        ) as invocation:
            raise error()
    assert invocation is not None
    assert not invocation.workspace.storage.path.exists()


async def test_core_refuses_an_anonymous_project(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    project = a_project(root)
    app = Octomate()
    app.workspaces.projects = await a_registry(project)
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id="im",
            chat_type="thread",
            chat_id="room",
            channel_thread_id="turn",
        ),
        project=project,
        owner_id=project.owner_id,
    )
    with pytest.raises(UnregisteredProjectError):
        async with app.invocations.invoke(
            FakeAgent(id="inkling", octomate=app),
            preferences={"habitat": HabitatPreferences(name="native", mode="native")},
            owner_id=None,
            thread=thread,
            conversation=Conversation(thread_id=thread.id, agent_tentacle_id="inkling"),
        ):
            pytest.fail("An anonymous project invocation must not start")


async def test_sandbox_dispatch_refuses_before_preparing_anything(
    in_memory_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = Octomate()
    app.habitats.pools["native"] = replace(
        app.habitats.pool("native"),
        config=SbxHabitatConfig(image="sandbox@sha256:" + "a" * 64),
    )
    prepare = AsyncMock()
    monkeypatch.setattr(SbxHabitat, "prepare", prepare)
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id="im",
            chat_type="thread",
            chat_id="room",
            channel_thread_id="turn",
        )
    )
    agent = app.connect(FakeAgent(octomate=app))
    with pytest.raises(HabitatError, match="registered user"):
        async with app.invocations.invoke(
            agent,
            preferences=await app.invocations.resolve(agent, None),
            owner_id=None,
            thread=thread,
            conversation=Conversation(thread_id=thread.id, agent_tentacle_id=agent.id),
        ):
            pytest.fail("Sandbox execution must not fall back to the host")
    prepare.assert_not_awaited()
    assert not app.habitats.pool("native").residences
    assert not app.volumes.host_storage.volumes_dir.exists()


@pytest.mark.parametrize("kind", ["fake", "acp", "inkling"])
async def test_a_capable_agent_leases_the_owners_sandbox(
    in_memory_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    kind: Literal["fake", "acp", "inkling"],
) -> None:
    app = Octomate()
    app.habitats.pools["native"] = replace(
        app.habitats.pool("native"),
        config=SbxHabitatConfig(image="sandbox@sha256:" + "a" * 64),
    )
    monkeypatch.setattr(SbxHabitat, "prepare", prepare_mounts)
    monkeypatch.setattr(SbxHabitat, "stop", AsyncMock())
    monkeypatch.setattr(
        SbxHabitat,
        "run",
        AsyncMock(return_value=CommandResult(stdout="", stderr="", exit_code=0)),
    )
    owner = await a_user()
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id="im",
            chat_type="thread",
            chat_id="room",
            channel_thread_id="turn",
        )
    )
    agent: AgentTentacle[Any, Any]
    if kind == "acp":
        agent = AcpAgentTentacle(
            kind,
            app,
            config=AcpAgentConfig(provider=AcpProvider(command="unused")),
            deps=app.managers,
        )
    elif kind == "inkling":
        agent = InklingTentacle(
            kind,
            app,
            config=inkling_config("test"),
            models={"test": TestModel()},
            deps=app.managers,
        )
    else:
        agent = FakeAgent(octomate=app)
    app.connect(agent)
    preferences = await app.invocations.resolve(agent, owner.id)
    saved = AsyncMock(wraps=app.users.saved_preferences)
    monkeypatch.setattr(app.users, "saved_preferences", saved)
    try:
        async with app.invocations.invoke(
            agent,
            preferences=preferences,
            owner_id=owner.id,
            thread=thread,
            conversation=Conversation(thread_id=thread.id, agent_tentacle_id=agent.id),
        ) as invocation:
            saved.assert_not_awaited()
            assert invocation.habitat.config is app.habitats.pool("native").config
            habitat = invocation.habitat
            assert invocation.habitat.mode == (
                "workspace" if kind == "inkling" else "hosted"
            )
            assert isinstance(habitat, SbxHabitat)
            assert habitat.user_id == owner.id
            assert habitat.host_path == app.volumes.owner_root(owner.id)
            assert invocation.workspace.storage.path.is_dir()
            assert invocation.cwd == (
                PurePosixPath("/volumes/tree") / invocation.workspace.storage.path.name
            )
            assert invocation.home == (
                habitat.host_path / "profiles/sbx-workspace"
                if kind == "inkling"
                else PurePosixPath("/volumes/profiles/sbx")
            )
            residence = app.habitats.pool("native").residences[owner.id]
            assert residence.invocations == {invocation.id}
            if kind == "acp":
                other = FakeAgent(id="workspace", octomate=app)
                other.config.habitat.mode = "workspace"
                app.connect(other)
                async with app.invocations.invoke(
                    other,
                    preferences=await app.invocations.resolve(other, owner.id),
                    owner_id=owner.id,
                    thread=thread,
                    conversation=Conversation(
                        thread_id=thread.id, agent_tentacle_id=other.id
                    ),
                ) as peer:
                    assert peer.habitat is not habitat
                    assert peer.habitat.reh is habitat.reh is residence.habitat.reh
                    assert (
                        peer.habitat.mounts
                        is habitat.mounts
                        is residence.habitat.mounts
                    )
                    assert (
                        peer.habitat.resources
                        is habitat.resources
                        is residence.habitat.resources
                    )
                    assert residence.habitat.mode == "hosted"
                    assert peer.habitat.mode == "workspace"
                    assert invocation.habitat.mode == "hosted"
        assert not residence.invocations
        assert not invocation.workspace.storage.path.exists()
    finally:
        await app.habitats.close()


async def test_failed_mounted_directory_preparation_prevents_dispatch(
    in_memory_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await a_user()
    app = Octomate()
    thread = await app.threads.ensure(
        ThreadKey(channel_tentacle_id="im", chat_type="dm", chat_id="failed-mount"),
        owner_id=owner.id,
    )
    monkeypatch.setattr(
        NativeHabitat,
        "run",
        AsyncMock(
            return_value=CommandResult(
                stdout="", stderr="read-only volume", exit_code=1
            )
        ),
    )
    stop = AsyncMock()
    monkeypatch.setattr(NativeHabitat, "stop", stop)
    conversation = Conversation(thread_id=thread.id, agent_tentacle_id="unused")
    with pytest.raises(OSError, match="read-only volume"):
        async with app.invocations.invoke(
            FakeAgent(id=conversation.agent_tentacle_id, octomate=app),
            preferences={"habitat": HabitatPreferences(name="native", mode="native")},
            owner_id=owner.id,
            thread=thread,
            conversation=conversation,
        ):
            pytest.fail("An unprepared invocation was dispatched")
    stop.assert_awaited_once()


async def test_native_mounts_persist_owner_files_and_reject_a_conflicting_link(
    tmp_path: Path,
) -> None:
    volume = Volume(
        owner_id=uuid7(),
        storage=HostDirectory(tmp_path / "owner" / "profiles" / "native"),
        usage="native",
    )
    alias = volume.path.parent / ".mounts" / str(volume.id)
    async with volume():
        first = NativeHabitat(mode="native")
        await first.prepare(volume)
        assert alias.is_symlink()
        assert alias.readlink() == Path("../native")
        assert alias.resolve() == first.path(volume) == volume.path.resolve()
        (first.path(volume) / "session").write_text("retained")
        alias.unlink()
        alias.symlink_to(volume.path, target_is_directory=True)
        second = NativeHabitat(mode="native")
        await second.prepare(volume)
        assert alias.readlink() == Path("../native")
        assert (second.path(volume) / "session").read_text() == "retained"
        alias.unlink()
        other = tmp_path / "other-owner"
        other.mkdir()
        alias.symlink_to(other, target_is_directory=True)
        with pytest.raises(OSError, match="Could not mount"):
            await second.prepare(volume)
        assert alias.resolve() == other
        assert (volume.path / "session").read_text() == "retained"
