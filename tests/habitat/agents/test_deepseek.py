"""Guest process ownership and habitat-scoped DSH connection reuse."""

import asyncio
import json
import os
import sys
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from copy import copy
from dataclasses import replace
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock, MagicMock

import anyio
import httpx2
import pytest
from pydantic import HttpUrl, SecretStr
from pydantic_ai.exceptions import AgentRunError
from pydantic_ai.providers.deepseek import DeepSeekProvider
from uuid_utils.compat import uuid7
from websockets.asyncio.client import ClientConnection

from octomate import Octomate
from octomate.config import OctomateConfig
from octomate.config.agents.deepseek import DeepseekConfig
from octomate.config.habitat import (
    NativeHabitatConfig,
    SbxHabitatConfig,
    SrtHabitatConfig,
)
from octomate.habitat import HabitatError, NativeHabitat
from octomate.habitat.sbx import SbxHabitat
from octomate.habitat.srt import SrtHabitat
from tentacles.deepseek import DeepseekTentacle
from tentacles.deepseek import ink as ink_module
from tentacles.deepseek.client import DeepseekApiClient
from tentacles.deepseek.process import DeepseekProcess
from tentacles.deepseek.schema import DeepseekMcpConnection
from tentacles.deepseek.wire import MuxFrame
from tests.agent.deepseek.test_process import fake_dsh
from tests.habitat.agents.test_claude import executable as executable
from tests.habitat.test_contracts import IMAGE


def habitat(tmp_path: Path, executable: str = "sbx") -> SbxHabitat:
    return SbxHabitat(
        mode="hosted",
        config=SbxHabitatConfig(image=IMAGE, executable=executable),
        user_id=uuid7(),
        host_path=tmp_path,
        mounts={
            "home": PurePosixPath(tmp_path),
            "environments": None,
            "attachments": None,
            "tmp": None,
            "working": {},
        },
    )


async def test_workspace_refuses_a_web_server_without_the_guest_plugin(
    tmp_path: Path,
) -> None:
    sandbox = habitat(tmp_path)
    sandbox.mode = "workspace"
    binary, _ = fake_dsh(tmp_path)
    process = DeepseekProcess(
        executable=str(binary),
        port=0,
        extra_args=[],
        dsh_home=sandbox.workspace_home / ".dsh",
        ready_timeout=10,
        habitat=sandbox,
        cwd="/volumes/projects/isolated",
    )
    with pytest.raises(HabitatError, match="without its remote workspace"):
        await process.start()
    assert process.process is None
    assert process.runtime_home is None
    assert not process.relays


@pytest.mark.parametrize("named", [False, True])
async def test_guest_owns_private_home_listener_and_child(
    tmp_path: Path, executable: Path, monkeypatch: pytest.MonkeyPatch, named: bool
) -> None:
    binary = tmp_path / "dsh"
    binary.write_text(
        f"#!{sys.executable}\n"
        + Path(__file__)
        .parents[2]
        .joinpath("agent/deepseek/fixtures/web_process.py")
        .read_text()
    )
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", f"{Path(sys.executable).parent}:{os.environ['PATH']}")
    published: list[int] = []

    @asynccontextmanager
    async def publish(self: SbxHabitat, port: int) -> AsyncGenerator[str]:
        published.append(port)
        try:
            yield f"http://127.0.0.1:{port}"
        finally:
            published.remove(port)

    monkeypatch.setattr(SbxHabitat, "publish", publish)
    process = DeepseekProcess(
        executable=str(binary),
        port=3081,
        extra_args=[],
        dsh_home=tmp_path / ".dsh",
        ready_timeout=5,
        habitat=habitat(tmp_path, str(executable)),
        env={"DSH_TEST_LOG": str(tmp_path / "process.json")},
    )
    assert isinstance(process.habitat, SbxHabitat)
    original = process.habitat.cli
    install = AsyncMock(returncode=0)
    installed = MagicMock()
    installed.__aenter__.return_value = install
    cli = MagicMock(
        side_effect=lambda *args, **kwargs: (
            installed if "set-custom" in args else original(*args, **kwargs)
        )
    )
    monkeypatch.setattr(process.habitat, "cli", cli)
    monkeypatch.setattr(process.habitat, "control", AsyncMock())
    if named:
        process.provider = DeepSeekProvider(api_key="synthetic-key")
    endpoint = await process.start()
    try:
        assert endpoint.port in published
        assert process.launch_token is not None
        assert process.launch_token.get_secret_value() == "guest-token"
        async with httpx2.AsyncClient() as client:
            response = await client.get(str(endpoint))
            assert response.text == "guest-ready"
        info = json.loads((tmp_path / "process.json").read_text())
        home = Path(info["home"])
        assert home != process.dsh_home
        assert await anyio.Path(home).is_dir()
        assert info["cwd"] == str(tmp_path)
        if named:
            install.communicate.assert_awaited_once_with(b"synthetic-key")
            scope, launch = cli.call_args_list
            assert "--host=api.deepseek.com" in scope.args
            placeholder = next(
                arg.split("=", 1)[1]
                for arg in scope.args
                if arg.startswith("--placeholder=")
            )
            assert f"--env=DEEPSEEK_API_KEY={placeholder}" in launch.args
            assert "synthetic-key" not in repr((info, launch.args))
        else:
            settings = next(item for item in info["patch"] if item["id"] == "settings")
            assert settings["config"]["path"] == str(process.dsh_home / "settings.yaml")
    finally:
        await asyncio.wait_for(process.stop(), 10)
    assert not published
    assert not await anyio.Path(home).exists()
    with pytest.raises(ProcessLookupError):
        os.kill(info["pid"], 0)


@pytest.mark.parametrize("srt", [False, True])
async def test_pool_reuses_each_habitat_routes_sessions_and_releases_resources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, srt: bool
) -> None:
    processes: list[DeepseekProcess] = []
    stopped: list[DeepseekProcess] = []
    clients: list[AsyncMock] = []

    async def start(process: DeepseekProcess) -> HttpUrl:
        processes.append(process)
        return HttpUrl(f"http://127.0.0.1:{4000 + len(processes)}")

    async def stop(process: DeepseekProcess) -> None:
        stopped.append(process)

    async def frames(socket: ClientConnection) -> AsyncIterator[tuple[str, MuxFrame]]:
        queue: asyncio.Queue[tuple[str, MuxFrame]] = asyncio.Queue()
        while True:
            yield await queue.get()

    def client(base_url: HttpUrl, http_client: httpx2.AsyncClient) -> AsyncMock:
        mock = AsyncMock(spec=DeepseekApiClient)
        mock.base_url = base_url
        mock.mux_frames.side_effect = frames

        async def close(*args: None) -> None:
            await http_client.aclose()

        mock.__aexit__.side_effect = close
        clients.append(mock)
        return mock

    monkeypatch.setattr(DeepseekProcess, "start", start)
    monkeypatch.setattr(DeepseekProcess, "stop", stop)
    monkeypatch.setattr(ink_module, "DeepseekApiClient", client)
    first, second = (
        (
            SrtHabitat(
                mode="workspace",
                config=SrtHabitatConfig(reh_dir=Path("/runtime")),
                user_id=uuid7(),
                host_path=tmp_path,
            ),
            SrtHabitat(
                mode="workspace",
                config=SrtHabitatConfig(reh_dir=Path("/runtime")),
                user_id=uuid7(),
                host_path=tmp_path,
            ),
        )
        if srt
        else (habitat(tmp_path), habitat(tmp_path))
    )
    env = {"UV_CACHE_DIR": str(tmp_path / "cache")}
    host = Octomate(
        config=OctomateConfig(
            habitats={"managed": first.config, "local": NativeHabitatConfig()}
        )
    )
    agent = DeepseekTentacle(
        host,
        config=DeepseekConfig.model_validate(
            {
                "habitat": {"name": "local"},
                "native": {
                    "executable": "/native/bin/dsh",
                    "port": 4090,
                    "dsh_home": tmp_path / "native-dsh",
                },
            }
        ),
        deps=host.managers,
    )
    async with agent.ink as ink:
        with pytest.raises(AgentRunError, match="no active habitat connection"):
            await ink.acquire(session_id="unknown")
        connections = await asyncio.gather(
            *(
                ink.acquire(
                    first,
                    home=tmp_path,
                    env=env,
                    session_id=f"session-{index}",
                )
                for index in range(4)
            )
        )
        assert all(connection is connections[0] for connection in connections)
        other = await ink.acquire(second, home=tmp_path, env=env, session_id="other")
        assert other is not connections[0]
        assert len(processes) == 3  # core discovery plus the two habitats
        assert processes[0].executable == "/native/bin/dsh"
        assert processes[0].port == 4090
        assert processes[0].dsh_home == tmp_path / "native-dsh"
        for process in processes[1:]:
            assert process.executable == ("/native/bin/dsh" if srt else "dsh")
            assert process.port == 0
            assert process.dsh_home == tmp_path / ".dsh"
        del host.habitats.pools["local"]
        assert await ink.acquire(session_id="session-1") is connections[0]
        assert await ink.acquire(session_id="other") is other
        assert connections[0].client.base_url == HttpUrl("http://127.0.0.1:4002")
        with pytest.raises(ValueError, match="another habitat"):
            await ink.acquire(second, home=tmp_path, env=env, session_id="session-1")
        alternate_habitat = copy(first)
        alternate_habitat.mode = "hosted" if srt else "workspace"
        tmp_dir = PurePosixPath("/volumes/tmp") / str(uuid7())
        alternate = await ink.acquire(
            alternate_habitat, home=tmp_path, env=env, tmp_dir=tmp_dir
        )
        tmp = str(tmp_dir)
        assert processes[-1].additional_dirs == (tmp,)
        if alternate_habitat.mode == "workspace":
            assert "TMPDIR" not in processes[-1].env
            command = alternate_habitat.workspace_command(
                ("node",),
                cwd="/project",
                additional_dirs=processes[-1].additional_dirs,
                tmp_dir=tmp_dir,
            )
            assert command[command.index("TMPDIR") + 1] == tmp
            assert command.count(tmp) == 3
        else:
            assert processes[-1].env["TMPDIR"] == tmp
        assert alternate is not connections[0]
        assert processes[-1].habitat is alternate_habitat
        await first.resources.aclose()
        assert not alternate.running
        assert not connections[0].running
        assert other.running
        with pytest.raises(AgentRunError, match="no active habitat connection"):
            await ink.acquire(session_id="session-1")
        replacement = await ink.acquire(
            first, home=tmp_path, env=env, session_id="session-1"
        )
        assert replacement is not connections[0]
        assert processes[-1].dsh_home == tmp_path / ".dsh"
        conversation_id = uuid7()
        mcp = DeepseekMcpConnection(
            url=f"{first.core_url}/mcp",
            conversation_id=conversation_id,
            bearer=SecretStr("owner-runtime-token"),
        )
        moving = await ink.acquire(
            first,
            home=tmp_path,
            conversation_id=conversation_id,
            session_id="moving",
            mcp=mcp,
        )
        peer_mcp = replace(mcp, conversation_id=uuid7())
        cwd = str(tmp_path / "primary")
        extra = str(tmp_path / "extra")
        peer = await ink.acquire(
            first,
            home=tmp_path,
            conversation_id=peer_mcp.conversation_id,
            session_id="peer",
            cwd=cwd,
            additional_dirs=(extra,),
            mcp=peer_mcp,
        )
        assert processes[-2].mcp == mcp
        assert processes[-1].mcp == peer_mcp
        assert processes[-1].additional_dirs == (extra,)
        await peer.subscribe("peer")
        with pytest.raises(ValueError, match="workspace"):
            await ink.acquire(
                first,
                home=tmp_path,
                conversation_id=peer_mcp.conversation_id,
                cwd=cwd,
                mcp=peer_mcp,
            )
        await peer.unsubscribe("peer")
        previous = peer
        peer = await ink.acquire(
            first,
            home=tmp_path,
            conversation_id=peer_mcp.conversation_id,
            session_id="peer",
            cwd=cwd,
            mcp=peer_mcp,
        )
        assert not previous.running
        assert not processes[-1].additional_dirs
        assert (
            await ink.acquire(
                first,
                home=tmp_path,
                conversation_id=conversation_id,
                mcp=mcp,
            )
            is moving
        )
        provider = DeepSeekProvider(api_key="synthetic")
        await moving.subscribe("moving")
        with pytest.raises(ValueError, match="provider"):
            await ink.acquire(
                first, home=tmp_path, conversation_id=conversation_id, provider=provider
            )

        with pytest.raises(ValueError, match="MCP identity"):
            await ink.acquire(
                first,
                home=tmp_path,
                conversation_id=conversation_id,
                mcp=replace(mcp, bearer=SecretStr("replacement-token")),
            )
        with pytest.raises(ValueError, match="active"):
            await ink.acquire(
                second,
                home=tmp_path,
                conversation_id=conversation_id,
                session_id="moving",
            )
        await moving.unsubscribe("moving")
        named = await ink.acquire(
            first,
            home=tmp_path,
            conversation_id=conversation_id,
            session_id="moving",
            mcp=mcp,
            provider=provider,
        )
        assert not moving.running
        assert named.running
        assert peer.running
        assert processes[-1].provider is provider
        assert await ink.acquire(session_id="moving") is named
        moved = await ink.acquire(
            second,
            home=tmp_path,
            conversation_id=conversation_id,
            session_id="moving",
            mcp=replace(mcp, url=f"{second.core_url}/mcp"),
        )
        assert not moving.running
        assert not named.running
        assert moved.running
        assert peer.running
        assert await ink.acquire(session_id="moving") is moved
        assert await ink.acquire(session_id="peer") is peer
        native = NativeHabitat(
            mode="native", host_profiles={agent.id: tmp_path / "host-dsh"}
        )
        await ink.acquire(native, home=tmp_path / "private", conversation_id=uuid7())
        assert processes[-1].settings_home == tmp_path / "host-dsh"
        assert processes[-1].dsh_home == tmp_path / "private/.dsh"
        ungranted = NativeHabitat(mode="native")
        await ink.acquire(ungranted, home=tmp_path / "private", conversation_id=uuid7())
        assert processes[-1].settings_home is None
        assert processes[-1].dsh_home == tmp_path / "private/.dsh"
    await first.resources.aclose()
    await second.resources.aclose()
    assert len(stopped) == 12
    for mock in clients:
        mock.__aexit__.assert_awaited_once()


@pytest.mark.parametrize("silent", [False, True])
async def test_failed_guest_start_reaps_child_and_preserves_diagnostics(
    tmp_path: Path,
    executable: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    silent: bool,
) -> None:
    binary = tmp_path / "dsh"
    info_path = tmp_path / "failed.json"
    binary.write_text(
        f"#!{sys.executable}\n"
        "import json, os, time, sys\n"
        "from pathlib import Path\n"
        f"Path({str(info_path)!r}).write_text(json.dumps({{'pid': os.getpid(), 'home': os.environ['DSH_HOME']}}))\n"
        "print('provider initialization failed', file=sys.stderr, flush=True)\n"
        + ("time.sleep(60)\n" if silent else "sys.exit(17)\n")
    )
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", f"{Path(sys.executable).parent}:{os.environ['PATH']}")
    process = DeepseekProcess(
        executable=str(binary),
        port=0,
        extra_args=[],
        dsh_home=tmp_path / ".dsh",
        ready_timeout=5,
        habitat=habitat(tmp_path, str(executable)),
    )
    with pytest.raises(TimeoutError if silent else RuntimeError):
        await process.start()
    info = json.loads(info_path.read_text())
    assert "provider initialization failed" in caplog.text
    assert not await anyio.Path(info["home"]).exists()
    with pytest.raises(ProcessLookupError):
        os.kill(info["pid"], 0)
