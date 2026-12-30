"""The real SDK router over a scripted process's habitat stdio."""

import asyncio
import json
import os
import sys
from copy import copy
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import Literal
from unittest.mock import AsyncMock, Mock

import pytest
from httpx2 import URL
from logfire.testing import TestExporter
from openai_codex import AsyncThread, CodexConfig
from openai_codex.errors import CodexError, TransportClosedError
from openai_codex.generated.v2_all import (
    ReviewTarget,
    ThreadForkResponse,
    ThreadResumeResponse,
    ThreadStartResponse,
)
from opentelemetry import trace
from pydantic import BaseModel, HttpUrl, SecretStr
from uuid_utils.compat import uuid7

from octomate.config.agents import CodexConfig as AgentCodexConfig
from octomate.config.habitat import SbxHabitatConfig, SrtHabitatConfig
from octomate.config.providers import ProvidersConfig
from octomate.habitat import (
    HabitatError,
    ManagedHabitat,
    NativeHabitat,
)
from octomate.habitat.sbx import SbxHabitat
from octomate.habitat.srt import SrtHabitat
from octomate.inference.openai import OpenAIProvider
from octomate.managers.commands import CommandManager
from octomate.managers.habitat import HabitatPool
from octomate.nerve import Nerve
from octomate.providers import ProviderRegistry
from octomate.schemas.habitat import InvocationScope
from octomate.telemetry import TraceEnvironment
from octomate.types.json import JsonObject
from tentacles.codex import pool as codex_pool
from tentacles.codex.client import SharedCodex
from tentacles.codex.ink import CodexInk, ThreadBinding
from tests.habitat.test_contracts import IMAGE
from tests.support.managers import a_workspace_manager

pytestmark = pytest.mark.timeout(20)


class ProcessInfo(BaseModel):
    pid: int
    argv: list[str]
    environment: dict[str, str]
    trace: dict[str, str] | None = None


class EchoResponse(BaseModel):
    text: str


async def test_workspace_preserves_and_rejects_persistent_executor_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", SharedCodex)
    config = tmp_path / "environments.toml"
    config.write_text("include_local = true\n")
    pool = codex_pool.CodexClientPool(
        CodexConfig(), handler=AsyncMock(), instrument=False, handle_request=AsyncMock()
    )
    pool.watch_notifications = AsyncMock()
    with pytest.raises(HabitatError, match="no persistent environments"):
        await pool.acquire(
            SrtHabitat(
                mode="workspace",
                config=SrtHabitatConfig(reh_dir=Path("/runtime")),
                user_id=uuid7(),
                host_path=tmp_path,
            ),
            env={"CODEX_HOME": str(tmp_path)},
        )
    assert config.read_text() == "include_local = true\n"


async def test_native_clients_isolate_memory_and_preserve_user_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", SharedCodex)
    source = tmp_path / "operator"
    source.mkdir()
    config = CodexConfig(
        launch_args_override=(
            sys.executable,
            str(Path(__file__).parents[2] / "agent/codex/fixtures/stdio_sbx.py"),
            "--debug=false",
            "exec",
            "sbx",
            "codex",
        ),
        env={
            "CODEX_TEST_LOG": str(tmp_path / "process.json"),
            "CODEX_HOME": str(source),
        },
    )
    ink = CodexInk(
        AgentCodexConfig(runtime=config),
        agent_id="codex",
        mcp_url=URL("http://127.0.0.1:9000/mcp"),
        handler=AsyncMock(return_value={}),
    )
    ink.pool.watch_notifications = ink.watch_runtime
    homes = [tmp_path / str(uuid7()) / "config/.codex" for _ in range(2)]
    for home in homes:
        home.mkdir(parents=True)
        (home / "auth.json").write_text('{"OPENAI_API_KEY":"synthetic-user-login"}')
        (home / "config.toml").write_text('model="user-model"\n')
    try:
        first = await ink.pool.acquire(
            NativeHabitat(mode="native"), home=homes[0].parent
        )
        later = await ink.pool.acquire(
            NativeHabitat(mode="native"), home=homes[0].parent
        )
        other = await ink.pool.acquire(
            NativeHabitat(mode="native"), home=homes[1].parent
        )
        assert first is later
        assert first is not other
        assert first is not ink.pool.core_client
        probes = [
            await client._client.request("probe", {}, response_model=ProcessInfo)
            for client in (first, other)
        ]
        assert probes[0].pid != probes[1].pid
        assert [probe.environment["CODEX_HOME"] for probe in probes] == ["", ""]
        assert [probe.environment["HOME"] for probe in probes] == [
            str(home.parent) for home in homes
        ]
        for home, client in zip(homes, (first, other), strict=True):
            assert not (home / "auth.json").is_symlink()
            assert (
                home / "auth.json"
            ).read_text() == '{"OPENAI_API_KEY":"synthetic-user-login"}'
            assert (home / "config.toml").read_text() == 'model="user-model"\n'
            assert not (home / "config.toml").is_symlink()
            assert (
                f"sqlite_home={json.dumps(str(home))}"
                in client.transport.config.config_overrides
            )
            assert "features.memories=true" in client.transport.config.config_overrides
            assert (
                "memories.generate_memories=true"
                in client.transport.config.config_overrides
            )
            assert (
                "memories.use_memories=true" in client.transport.config.config_overrides
            )
        (homes[0] / "memories").mkdir()
        (homes[0] / "memories/MEMORY.md").write_text("alice-only")
        assert not (homes[1] / "memories/MEMORY.md").exists()
        thread = await first._client.request(
            "thread/start", {}, response_model=ThreadStartResponse
        )
        assert await ink.pool.acquire(thread_id=thread.thread.id) is first
        with pytest.raises(ValueError, match="already open in another habitat"):
            await ink.pool.acquire(
                NativeHabitat(mode="native"),
                env={"CODEX_HOME": str(homes[1])},
                thread_id=thread.thread.id,
            )
    finally:
        await ink.close()
    assert first.transport.closing
    assert other.transport.closing


async def test_one_habitat_keeps_workspace_and_hosted_clients_separate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", SharedCodex)
    monkeypatch.setattr(SharedCodex, "start", AsyncMock())
    exporter = TraceEnvironment("https://example.org/traces", SecretStr("test-token"))
    monkeypatch.setattr(codex_pool, "octomate_trace_environment", lambda: exporter)
    pool = codex_pool.CodexClientPool(
        CodexConfig(),
        host_executable=tmp_path / "codex",
        handler=AsyncMock(),
        instrument=True,
        handle_request=AsyncMock(),
    )
    habitat = SbxHabitat(
        mode="workspace",
        config=SbxHabitatConfig(image=IMAGE),
        user_id=uuid7(),
        host_path=tmp_path,
    )
    await pool.start(watch_notifications=AsyncMock())
    try:
        guest = copy(habitat)
        guest.mode = "hosted"
        workspace = await pool.acquire(habitat, home=tmp_path)
        hosted = await pool.acquire(guest, home=tmp_path)
        assert workspace.habitat is habitat
        assert hosted.habitat is guest
        assert workspace.transport.config.codex_bin == str(tmp_path / "codex")
        assert hosted.transport.config.codex_bin is None
        assert (
            exporter.as_env().items() <= (workspace.transport.config.env or {}).items()
        )
        assert exporter.as_env().keys().isdisjoint(hosted.transport.config.env or {})
        assert all(
            exporter.endpoint not in option
            for option in hosted.transport.config.config_overrides
        )
        assert await pool.acquire(habitat) is workspace
        assert await pool.acquire(guest) is hosted
        pool.bind_thread(workspace, "active")
        with pytest.raises(ValueError, match="another habitat"):
            await pool.acquire(guest, thread_id="active")
    finally:
        await pool.close()


def test_codex_requires_a_provider_that_preserves_the_configured_name() -> None:
    with pytest.raises(TypeError, match="named OpenAI-compatible provider"):
        SharedCodex(
            CodexConfig(),
            handler=AsyncMock(),
            instrument=False,
            provider=OpenAIProvider(api_key="synthetic"),
        )


async def test_hosted_codex_logs_in_with_only_the_proxy_placeholder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = ProviderRegistry(
        ProvidersConfig.model_validate(
            [{"type": "openai", "api_key": "synthetic-private-key"}]
        )
    )
    habitat = SbxHabitat(
        mode="hosted",
        config=SbxHabitatConfig(image=IMAGE),
        user_id=uuid7(),
        host_path=tmp_path,
    )
    client = SharedCodex(
        CodexConfig(cwd=str(tmp_path)),
        handler=AsyncMock(),
        instrument=False,
        habitat=habitat,
        provider=registry.get("openai"),
    )
    resident = Mock(return_value=AsyncMock())
    monkeypatch.setattr(habitat, "resident", resident)
    config = Mock(
        model_provider=client.provider_id,
        model_extra={"cli_auth_credentials_store": "ephemeral"},
    )
    monkeypatch.setattr(
        client._client, "request", AsyncMock(return_value=Mock(config=config))
    )
    login = AsyncMock()
    monkeypatch.setattr(client._client, "account_login_start", login)
    async with client.connection:
        await client.connect()
        await client.login()
    credential = resident.call_args.kwargs["credential"]
    assert credential.key.get_secret_value() == "synthetic-private-key"
    assert credential.endpoints == (
        HttpUrl("https://api.openai.com/v1/responses"),
        HttpUrl("https://api.openai.com/v1/responses/compact"),
    )
    assert login.call_args.args[0].root.api_key == credential.placeholder
    assert "synthetic-private-key" not in repr(resident.call_args)
    assert "synthetic-private-key" not in repr(login.call_args)


@pytest.mark.parametrize("same_sdk_name", [False, True])
async def test_native_clients_isolate_providers_in_one_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, same_sdk_name: bool
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", SharedCodex)
    monkeypatch.setattr(SharedCodex, "start", AsyncMock())
    registry = ProviderRegistry(
        ProvidersConfig.model_validate(
            [
                {"name": "first", "type": "openai", "api_key": "one"},
                {"name": "second", "type": "openai", "api_key": "two"},
            ]
        )
    )
    first = registry.get("first")
    second = registry.get("second")
    assert first is not None
    assert second is not None
    if same_sdk_name:
        monkeypatch.setattr(type(first), "name", "openai")
        assert first.name == second.name
    assert registry.get("first") is first
    assert first.base_url == second.base_url == "https://api.openai.com/v1/"
    assert first.client.api_key == "one"
    assert second.client.api_key == "two"
    pool = codex_pool.CodexClientPool(
        CodexConfig(),
        handler=AsyncMock(),
        instrument=False,
        handle_request=AsyncMock(),
        provider=first,
    )
    habitat = NativeHabitat(mode="native")
    await pool.start(watch_notifications=AsyncMock())
    try:
        a, b, host = await asyncio.gather(
            pool.acquire(habitat, home=tmp_path, provider=first),
            pool.acquire(habitat, home=tmp_path, provider=second),
            pool.acquire(habitat, home=tmp_path),
        )
        assert len({a, b, host, pool.core_client}) == 4
        assert a.provider_id == "octomate-first"
        assert b.provider_id == "octomate-second"
        assert a.provider is first
        assert b.provider is second
        assert host.provider is None
        assert not any(
            "model_provider" in arg for arg in host.transport.config.config_overrides
        )
        assert not any(
            "octomate-first" in arg for arg in b.transport.config.config_overrides
        )
        assert await pool.acquire(habitat, home=tmp_path, provider=second) is b
        assert await pool.acquire() is pool.core_client
        with pytest.raises(ValueError, match="another provider"):
            await pool.acquire(habitat)
        pool.bind_thread(a, "active")
        with pytest.raises(ValueError, match="another provider"):
            await pool.acquire(thread_id="active", provider=second)
        with pytest.raises(ValueError, match="another provider"):
            await pool.acquire(provider=second)
        assert (
            await pool.acquire(
                habitat, home=tmp_path, provider=second, thread_id="active"
            )
            is b
        )
        with pytest.raises(ValueError, match="already open"):
            pool.bind_thread(b, "active")
        with pytest.raises(ValueError, match="another habitat"):
            await pool.acquire(
                habitat, home=tmp_path / "other", provider=second, thread_id="active"
            )
        assert await pool.acquire(thread_id="active") is a
    finally:
        await pool.close()


@pytest.mark.parametrize("method", ["thread/start", "thread/resume", "thread/fork"])
async def test_ink_reuses_and_isolates_habitat_clients(
    sandbox: SbxHabitat,
    config: CodexConfig,
    tmp_path: Path,
    method: Literal["thread/start", "thread/resume", "thread/fork"],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", SharedCodex)
    handler = AsyncMock(return_value={})
    invalidated = asyncio.Event()
    commands = Mock(spec=CommandManager)
    commands.invalidate.side_effect = lambda **_: invalidated.set()
    ink = CodexInk(
        AgentCodexConfig(runtime=config),
        agent_id="codex",
        mcp_url=URL("http://127.0.0.1:9000/mcp"),
        handler=handler,
        commands=commands,
    )
    ink.pool.watch_notifications = ink.watch_runtime
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    other = SbxHabitat(
        mode="hosted",
        config=sandbox.config,
        host_path=sandbox.host_path,
        mounts=sandbox.mounts,
        user_id=uuid7(),
    )
    try:
        peers = await asyncio.gather(
            *(
                ink.pool.acquire(sandbox, env={"CODEX_HOME": str(first / ".codex")})
                for _ in range(4)
            )
        )
        assert all(runtime is peers[0] for runtime in peers)
        runtime = peers[0]
        sibling = await ink.pool.acquire(
            other, env={"CODEX_HOME": str(second / ".codex")}
        )
        assert sibling is not runtime
        assert runtime is not await ink.pool.acquire()
        info = await runtime._client.request("probe", {}, response_model=ProcessInfo)
        peer = await sibling._client.request("probe", {}, response_model=ProcessInfo)
        assert info.pid != peer.pid
        assert info.environment["CODEX_HOME"] == str(first / ".codex")
        assert peer.environment["CODEX_HOME"] == str(second / ".codex")
        assert info.environment["PWD"] == str(first)
        response = await runtime._client.request(
            method,
            {"threadId": str(uuid7())},
            response_model={
                "thread/start": ThreadStartResponse,
                "thread/resume": ThreadResumeResponse,
                "thread/fork": ThreadForkResponse,
            }[method],
        )
        thread_id = response.thread.id
        assert await ink.pool.acquire(thread_id=thread_id) is runtime
        with pytest.raises(ValueError, match="already open in another habitat"):
            await ink.pool.acquire(other, thread_id=thread_id)
        ink.thread_bindings[thread_id] = ThreadBinding(uuid7())
        assert await ink.pool.acquire(sandbox, thread_id=thread_id) is runtime
        core_thread = str(uuid7())
        ink.thread_bindings[core_thread] = ThreadBinding(uuid7())
        peer_thread = str(uuid7())
        ink.thread_bindings[peer_thread] = ThreadBinding(uuid7())
        ink.pool.bind_thread(sibling, peer_thread)
        with pytest.raises(ValueError, match="no thread in this habitat"):
            await sibling.transport.handler("approve", {"threadId": thread_id})
        handler.assert_not_called()
        await runtime.transport.handler("approve", {"threadId": thread_id})
        handler.assert_awaited_once_with("approve", {"threadId": thread_id})
        await sandbox.resources.aclose()
        await asyncio.wait_for(invalidated.wait(), 1)
        assert thread_id not in ink.thread_bindings
        assert peer_thread in ink.thread_bindings
        assert core_thread in ink.thread_bindings
        assert await ink.pool.acquire(thread_id=thread_id) is runtime
        assert not (await ink.pool.acquire()).transport.closing
        assert (
            await sibling._client.request("probe", {}, response_model=ProcessInfo)
        ).pid == peer.pid
        replacement = await ink.pool.acquire(
            sandbox, env={"CODEX_HOME": str(first / ".codex")}
        )
        assert replacement is not runtime
    finally:
        await ink.close()
        await sandbox.resources.aclose()
        await other.resources.aclose()


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SbxHabitat:
    monkeypatch.setattr(SbxHabitat, "resident", SbxHabitat.bootstrap)
    executable = tmp_path / "sbx"
    executable.write_text(
        f"#!{sys.executable}\n"
        + Path(__file__)
        .parents[2]
        .joinpath("agent/codex/fixtures/stdio_sbx.py")
        .read_text()
    )
    executable.chmod(0o700)
    return SbxHabitat(
        mode="hosted",
        config=SbxHabitatConfig(executable=str(executable), image=IMAGE),
        user_id=uuid7(),
        host_path=tmp_path,
        mounts={
            "home": PurePosixPath(tmp_path / "home"),
            "environments": None,
            "attachments": None,
            "tmp": None,
            "working": {},
        },
    )


@pytest.fixture
def config(tmp_path: Path) -> CodexConfig:
    return CodexConfig(
        codex_bin="/guest/codex",
        cwd=str(tmp_path),
        config_overrides=('model="test model"',),
        env={
            "CODEX_TEST_LOG": str(tmp_path / "process.json"),
            "CODEX_HOME": "/guest/config",
            "HOME": "/guest",
            "PWD": "must-be-replaced",
        },
    )


@pytest.mark.parametrize("instrument", [False, True])
@pytest.mark.parametrize("override", [False, True])
async def test_guest_router_keeps_reading_during_approval(
    sandbox: SbxHabitat,
    config: CodexConfig,
    monkeypatch: pytest.MonkeyPatch,
    instrument: bool,
    override: bool,
    span_exporter: TestExporter,
) -> None:
    monkeypatch.setenv("CORE_ONLY", "must-not-reach-the-guest")
    if override:
        config = replace(config, launch_args_override=("custom-codex", "literal arg"))
    requested, release = asyncio.Event(), asyncio.Event()

    async def approve(method: str, params: JsonObject | None) -> JsonObject:
        assert method == "approve"
        requested.set()
        await release.wait()
        return {"decision": "accept"}

    span = trace.NonRecordingSpan(trace.SpanContext(1, 2, False, trace.TraceFlags(1)))
    async with SharedCodex(
        config, approve, instrument=instrument, habitat=sandbox
    ) as client:
        assert client.metadata.userAgent == "codex/0.171.0"
        with trace.use_span(span):
            first = await client._client.request(
                "probe",
                {"ask": True, "token": "must-not-be-traced"},
                response_model=ProcessInfo,
            )
        await requested.wait()
        second = await client._client.request("probe", {}, response_model=ProcessInfo)
        assert first.pid == second.pid
        assert (await client._client.next_notification()).method == "skills/changed"
        assert len(client.transport.requests) == 1
        release.set()
        assert (await client._client.next_notification()).method == "skills/changed"
        assert "guest diagnostic" in client.transport._stderr_tail()
    assert first.environment == {
        "PWD": config.cwd,
        "CODEX_HOME": "/guest/config",
        "HOME": "/guest",
    }
    expected = [
        "/guest/codex",
        "--config",
        'model="test model"',
        "app-server",
        "--listen",
        "stdio://",
    ]
    assert first.argv == (
        list(config.launch_args_override or ()) if override else expected
    )
    assert (first.trace is not None) is instrument
    if first.trace is not None:
        [rpc] = [
            span
            for span in span_exporter.exported_spans
            if span.name == "codex.rpc {method}"
            and span.parent is not None
            and span.parent.span_id == 2
        ]
        assert rpc.context is not None
        assert rpc.context.trace_id == 1
        assert first.trace["traceparent"] == (
            f"00-{rpc.context.trace_id:032x}-{rpc.context.span_id:016x}-01"
        )
        assert rpc.attributes is not None
        assert rpc.attributes["transport"] == "habitat-stdio"
    assert "must-not-be-traced" not in str(span_exporter.exported_spans_as_dict())
    assert client.transport.reader_thread is not None
    assert not client.transport.reader_thread.is_alive()
    with pytest.raises(ProcessLookupError):
        os.kill(first.pid, 0)


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        ("exit", "guest diagnostic"),
        ("invalid", "Invalid Codex protocol"),
        ("partial", "Incomplete Codex protocol"),
    ],
)
async def test_failed_initialization_releases_the_guest(
    sandbox: SbxHabitat, config: CodexConfig, tmp_path: Path, mode: str, message: str
) -> None:
    config = replace(config, env={**(config.env or {}), "CODEX_TEST_MODE": mode})
    client = SharedCodex(config, AsyncMock(), instrument=False, habitat=sandbox)
    with pytest.raises(CodexError, match=message) as caught:
        async with client:
            pytest.fail("Initialization should fail")
    assert client.transport.token is None
    assert "private-payload" not in str(caught.value)
    info = ProcessInfo.model_validate_json((tmp_path / "process.json").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(info.pid, 0)


@pytest.mark.parametrize("during_initialization", [False, True])
async def test_cancellation_releases_reader_and_guest(
    sandbox: SbxHabitat,
    config: CodexConfig,
    tmp_path: Path,
    during_initialization: bool,
) -> None:
    if during_initialization:
        config = replace(config, env={**(config.env or {}), "CODEX_TEST_MODE": "hang"})
    entered = asyncio.Event()
    client = SharedCodex(config, AsyncMock(), instrument=False, habitat=sandbox)

    async def run() -> None:
        async with client:
            entered.set()
            await client._client.request("hang", {}, response_model=ProcessInfo)

    task = asyncio.create_task(run())
    if during_initialization:
        # The subprocess cannot signal an asyncio event in this test process.
        while not (tmp_path / "process.json").exists():  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    else:
        await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert client.transport.token is None
    info = ProcessInfo.model_validate_json((tmp_path / "process.json").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(info.pid, 0)


async def test_closed_stream_fails_requests_without_hanging(
    sandbox: SbxHabitat, config: CodexConfig
) -> None:
    async with SharedCodex(
        config, AsyncMock(), instrument=False, habitat=sandbox
    ) as client:
        await client.close()
        assert client.transport.token is None
        with pytest.raises(TransportClosedError):
            await client._client.request("probe", {}, response_model=ProcessInfo)


async def test_large_rpc_round_trip_preserves_following_frames(
    sandbox: SbxHabitat, config: CodexConfig
) -> None:
    text = "large transcript\n" * 150_000
    async with SharedCodex(
        config, AsyncMock(), instrument=False, habitat=sandbox
    ) as client:
        response = await client._client.request(
            "echo", {"text": text}, response_model=EchoResponse
        )
        assert response.text == text
        following = await client._client.request(
            "probe", {}, response_model=ProcessInfo
        )
        assert following.pid > 0


@pytest.mark.parametrize("failed_request", [False, True])
async def test_context_exit_preserves_request_failure_but_reports_failed_close(
    sandbox: SbxHabitat, config: CodexConfig, failed_request: bool
) -> None:
    config = replace(
        config, env={**(config.env or {}), "CODEX_TEST_MODE": "close-failure"}
    )
    error = ValueError if failed_request else HabitatError
    message = "request failed" if failed_request else "exit 7"

    async def run() -> None:
        async with SharedCodex(config, AsyncMock(), instrument=False, habitat=sandbox):
            if failed_request:
                raise ValueError("request failed")

    with pytest.raises(error, match=message):
        await run()


async def test_invocations_reuse_clients_until_their_own_habitat_stops(
    sandbox: SbxHabitat, config: CodexConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspaces = a_workspace_manager()
    pool = HabitatPool(
        name="default",
        config=sandbox.config,
        nerve=Nerve(),
        volumes=workspaces.volumes,
    )
    monkeypatch.setattr(SbxHabitat, "prepare", AsyncMock())
    owner = InvocationScope(user_id=uuid7(), conversation_id=uuid7())
    peer = owner.model_copy(update={"conversation_id": uuid7()})
    other = InvocationScope(user_id=uuid7(), conversation_id=uuid7())
    residence = pool.residence(owner)
    separate = pool.residence(other)
    assert isinstance(residence.habitat, ManagedHabitat)
    assert isinstance(separate.habitat, ManagedHabitat)
    client = SharedCodex(
        config, AsyncMock(), instrument=False, habitat=residence.habitat
    )
    other_client = SharedCodex(
        config, AsyncMock(), instrument=False, habitat=separate.habitat
    )
    resident = Mock(wraps=residence.habitat.resident)
    monkeypatch.setattr(residence.habitat, "resident", resident)
    stopped: list[str] = []

    async def stop(habitat: SbxHabitat) -> None:
        closing = client if habitat is residence.habitat else other_client
        assert closing.transport.closing
        assert closing.transport.reader_thread is not None
        assert not closing.transport.reader_thread.is_alive()
        stopped.append(habitat.id)

    monkeypatch.setattr(SbxHabitat, "stop", stop)
    try:
        async with pool.enter(owner, uuid7()):
            await asyncio.gather(*(client.start() for _ in range(4)))
            first = await client._client.request(
                "probe", {}, response_model=ProcessInfo
            )
        assert not client.transport.closing
        async with (
            pool.enter(peer, uuid7()),
            pool.enter(other, uuid7()),
        ):
            await asyncio.gather(client.start(), other_client.start())
            replies = await asyncio.gather(
                *(
                    client._client.request("probe", {}, response_model=ProcessInfo)
                    for _ in range(4)
                )
            )
            separate_process = await other_client._client.request(
                "probe", {}, response_model=ProcessInfo
            )
            assert {reply.pid for reply in replies} == {first.pid}
            assert separate_process.pid != first.pid
            resident.assert_called_once()
        await pool.stop(residence)
        assert stopped == [residence.habitat.id]
        with pytest.raises(ProcessLookupError):
            os.kill(first.pid, 0)
        with pytest.raises(TransportClosedError, match="closed"):
            await client.start()
        still_running = await other_client._client.request(
            "probe", {}, response_model=ProcessInfo
        )
        assert still_running.pid == separate_process.pid
    finally:
        await pool.close()
    assert stopped == [residence.habitat.id, separate.habitat.id]
    with pytest.raises(ProcessLookupError):
        os.kill(separate_process.pid, 0)


async def test_cancelled_request_does_not_close_shared_client(
    sandbox: SbxHabitat, config: CodexConfig
) -> None:
    client = SharedCodex(config, AsyncMock(), instrument=False, habitat=sandbox)
    try:
        await client.start()
        first = await client._client.request("probe", {}, response_model=ProcessInfo)
        pending = asyncio.create_task(
            client._client.request("hang", {}, response_model=ProcessInfo)
        )
        assert (await client._client.next_notification()).method == "skills/changed"
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        second = await client._client.request("probe", {}, response_model=ProcessInfo)
        assert first.pid == second.pid
    finally:
        await sandbox.resources.aclose()
    with pytest.raises(ProcessLookupError):
        os.kill(first.pid, 0)


@pytest.mark.parametrize("os_sandbox", [True, False])
async def test_permission_updates_and_reviews_use_habitat_enforcement(
    os_sandbox: bool,
) -> None:
    handler = AsyncMock(return_value={})
    ink = CodexInk(
        AgentCodexConfig(),
        agent_id="codex",
        mcp_url=URL("http://core/mcp"),
        handler=handler,
    )
    client = SharedCodex(CodexConfig(), handler, instrument=False)
    client.habitat = Mock(spec=ManagedHabitat, os_sandbox=os_sandbox)
    client._client = AsyncMock()
    ink.pool.core_client = client
    conversation_id = uuid7()
    ink.thread_bindings["thread"] = ThreadBinding(conversation_id)
    await ink.set_permission_mode(
        "thread",
        conversation_id=conversation_id,
        mode="auto_review",
    )
    ink.start_command = AsyncMock()
    await ink.start_turn(
        AsyncThread(client, "thread"),
        "review",
        permission_mode="auto_review",
        cwd="/workspace",
        effort=None,
        model=None,
        review=ReviewTarget.model_validate({"type": "uncommittedChanges"}),
    )
    assert client._client.request.await_count == 2
    for call in client._client.request.await_args_list:
        method, payload = call.args
        assert method == "thread/settings/update"
        assert payload["approvalPolicy"] == "on-request"
        assert payload["approvalsReviewer"] == "auto_review"
        if os_sandbox:
            assert payload["permissions"] == "octomate-workspace"
            assert "sandboxPolicy" not in payload
        else:
            assert "permissions" not in payload
            assert payload["sandboxPolicy"] == {
                "type": "externalSandbox",
                "networkAccess": "enabled",
            }
    client._client._start_turn.assert_not_awaited()
