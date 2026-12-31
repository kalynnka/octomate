import asyncio
import json
import os
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx2
import pytest
import uvicorn
import yaml
from octomate_cli.history import ImportProgress, parse_since
from octomate_cli.streaming import deepseek as deepseek_stream
from octomate_cli.tentacles.claude import history as claude_history
from octomate_cli.tentacles.codex import history as codex_history
from octomate_cli.tentacles.deepseek import history as deepseek_history
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine

from desktop.host import DesktopServer, Setup, discover_reh_dir
from octomate import Octomate
from octomate.app import build_tentacle
from octomate.auth import current_user
from octomate.config import DesktopConfig, OctomateConfig
from octomate.config.auth import LocalAuthConfig
from octomate.config.channels import FastapiChannelConfig
from octomate.config.habitat import NativeHabitatConfig
from octomate.database import async_session
from octomate.events import RunErrorEvent
from octomate.schemas.runs import ExternalAgentRun
from octomate.schemas.thread import Thread
from octomate.telemetry import current_trace_id
from octomate.tentacles.desktop import DesktopTentacle
from octomate.tentacles.fastapi import FastapiTentacle
from tests.agent.claude.test_tailer import assistant_record, prompt_record
from tests.agent.codex.test_native_ingest import write_rollout
from tests.agent.deepseek.test_native_ingest import turn_events
from tests.support.users import a_user, auth_config


def test_parse_since_formats() -> None:
    now = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
    assert parse_since("all", now=now) is None
    assert parse_since("7d", now=now) == now - timedelta(days=7)
    assert parse_since("30", now=now) == now - timedelta(days=30)
    assert parse_since("24h", now=now) == now - timedelta(hours=24)
    assert parse_since("2026-12-01", now=now) == datetime(2026, 12, 1, tzinfo=UTC)


def test_activity_uses_the_conversation_clock_and_keeps_the_whole_session(
    tmp_path: Path,
) -> None:
    path = tmp_path / "rollout.jsonl"
    write_rollout(path)
    now = datetime(2026, 12, 30, tzinfo=UTC)
    since = now - timedelta(days=7)
    assert codex_history.inspect_session(path, since) is None
    records = path.read_text().splitlines()
    completion = json.loads(records[-1])
    completion["timestamp"] = since.isoformat()
    records[-1] = json.dumps(completion)
    path.write_text("\n".join(records) + "\n")
    ts = now.timestamp()
    os.utime(path, (ts, ts))
    session = codex_history.inspect_session(path, since)
    assert session is not None
    assert session.end_offset == path.stat().st_size
    assert codex_history.inspect_session(path, since + timedelta(seconds=1)) is None


def test_tail_probe_finds_end_offset_across_chunks_without_parsing_middle(
    tmp_path: Path,
) -> None:
    path = tmp_path / "rollout-large.jsonl"
    write_rollout(path)
    lines = path.read_text().splitlines()
    # Place a malformed middle payload > 200 KiB away from both head and tail.
    # A full-file scan would fail on it; head+tail probing never touches it.
    filler = json.dumps(
        {
            "timestamp": "2026-07-16T10:00:01Z",
            "type": "response_item",
            "payload": {"type": "message", "blob": "x" * 200_000},
        }
    )
    middle_broken = "{not-json-in-middle"
    body = "\n".join([lines[0], middle_broken, filler, *lines[1:]]) + "\n"
    trailing_open = '{"type":"event_msg","payload":{"type":"task_started"}}\n'
    partial = '{"type":"event_msg","truncated'
    path.write_text(body + trailing_open + partial)

    session = codex_history.inspect_session(path, None)
    assert session is not None
    assert session.end_offset == len(body.encode())


def test_history_ignores_children_links_and_open_turns_and_reports_damage(
    tmp_path: Path,
) -> None:
    root = tmp_path / "codex"
    folder = root / "archived_sessions"
    folder.mkdir(parents=True)
    path = folder / "rollout-parent.jsonl"
    write_rollout(path)
    original = path.read_bytes()
    path.write_bytes(
        original + b'{"type":"event_msg","payload":{"type":"task_started"}}\n'
    )
    (folder / "rollout-invalid.jsonl").write_bytes(b"{broken\n")
    (folder / "rollout-link.jsonl").symlink_to(path)
    (folder / "rollout-child.jsonl").write_bytes(
        original.replace(b'"originator"', b'"thread_source":"subagent","originator"')
    )
    sessions, errors = codex_history.discover_sessions(root, None)
    assert errors == 1
    assert [(item.path, item.end_offset) for item in sessions] == [
        (path, len(original))
    ]


def test_message_counting_for_codex_and_claude() -> None:
    assert (
        codex_history.count_message(
            b'{"type":"response_item","payload":{"type":"message","role":"user"}}'
        )
        == 1
    )
    assert (
        codex_history.count_message(
            b'{"type":"response_item","payload":{"type":"message","role":"assistant"}}'
        )
        == 1
    )
    assert (
        codex_history.count_message(
            b'{"type":"response_item","payload":{"type":"message","role":"developer"}}'
        )
        == 0
    )
    assert (
        codex_history.count_message(
            b'{"type":"event_msg","payload":{"type":"token_count"}}'
        )
        == 0
    )
    assert (
        claude_history.count_message(
            json.dumps(prompt_record("q", "hello", 1)).encode(),
        )
        == 1
    )
    assert (
        claude_history.count_message(
            json.dumps(
                assistant_record("q", 2, [{"type": "text", "text": "reply"}])
            ).encode(),
        )
        == 1
    )


async def test_cli_bulk_import_streams_concurrently_and_is_idempotent(
    in_memory_engine: AsyncEngine, tmp_path: Path
) -> None:
    owner = await a_user("alice")
    profiles = {name: tmp_path / name for name in ("codex", "claude", "deepseek")}
    config = OctomateConfig.model_validate(
        {
            "auth": auth_config().model_dump(mode="python"),
            "tentacles": {
                name: {"type": name, "host_provider": True, "host_profile": str(home)}
                for name, home in profiles.items()
            },
        }
    )
    app = Octomate(config=config)
    for name, agent in config.tentacles.items():
        app.connect(build_tentacle(name, agent, app))

    codex = profiles["codex"] / "sessions/2026/07/16/rollout-test.jsonl"
    claude = profiles["claude"] / "projects/-repo/sess-tail.jsonl"
    codex.parent.mkdir(parents=True)
    claude.parent.mkdir(parents=True)
    write_rollout(codex)
    records = [
        prompt_record("q", "hello", 1),
        assistant_record("q", 2, [{"type": "text", "text": "reply"}]),
    ]
    claude.write_text("".join(json.dumps(item) + "\n" for item in records))
    originals = {path: path.read_bytes() for path in (codex, claude)}

    events = [{"event": e} for e in turn_events(1, 0, "hello", "reply")]

    class FakeDshClient:
        def __init__(self, _url: str) -> None:
            pass

        def rpc(self, method: str, _args: dict[str, object]) -> dict[str, object]:
            if method == "session/list":
                return {
                    "items": [
                        {
                            "sessionId": "dsh-sess-1",
                            "updatedAt": 1,
                            "blank": False,
                        }
                    ]
                }
            raise AssertionError(f"unexpected rpc {method}")

        def snapshot(self, _session_id: str) -> dict[str, object]:
            return {"records": events, "hasMore": False, "cursor": len(events) - 1}

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(32)
    port = listener.getsockname()[1]
    ready = asyncio.Event()

    class ReadyServer(uvicorn.Server):
        async def startup(self, sockets: list[socket.socket] | None = None) -> None:
            await super().startup(sockets)
            ready.set()

    server = ReadyServer(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            lifespan="off",
            ws="websockets-sansio",
            log_level="error",
        )
    )
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    await ready.wait()

    updates: list[ImportProgress] = []
    try:
        assert app.auth is not None
        runtime_key = await app.auth.runtime_api_key(
            owner.id, agent_id="desktop", scopes=["hooks"]
        )
        assert runtime_key.bearer is not None
        token = runtime_key.bearer.get_secret_value()
        with patch.object(deepseek_stream, "DshHistoryClient", FakeDshClient):
            base_url = f"http://127.0.0.1:{port}"
            first_claude = await claude_history.import_sessions(
                base_url=base_url,
                since=None,
                concurrency=4,
                token=token,
                profile_dir=profiles["claude"],
                on_progress=updates.append,
            )
            first_codex = await codex_history.import_sessions(
                base_url=base_url,
                since=None,
                concurrency=4,
                token=token,
                profile_dir=profiles["codex"],
                on_progress=updates.append,
            )
            first_deepseek = await deepseek_history.import_sessions(
                base_url=base_url,
                since=None,
                concurrency=4,
                token=token,
                dsh_url="http://127.0.0.1:3080",
                profile_dir=profiles["deepseek"],
                on_progress=updates.append,
            )
            for summary in (first_claude, first_codex, first_deepseek):
                assert summary["done"] is True
                assert summary["conversationsTotal"] == 1
                assert summary["conversationsDone"] == 1
                assert summary["imported"] == 1
                assert summary["failed"] == 0
            assert (
                first_claude["messages"]
                + first_codex["messages"]
                + first_deepseek["messages"]
                >= 4
            )

            with patch.object(
                app.files,
                "content",
                side_effect=AssertionError(
                    "fast-skip must not decompress stored transcript"
                ),
            ):
                second_claude = await claude_history.import_sessions(
                    base_url=base_url,
                    since=None,
                    concurrency=4,
                    token=token,
                    profile_dir=profiles["claude"],
                )
                second_codex = await codex_history.import_sessions(
                    base_url=base_url,
                    since=None,
                    concurrency=4,
                    token=token,
                    profile_dir=profiles["codex"],
                )
                second_deepseek = await deepseek_history.import_sessions(
                    base_url=base_url,
                    since=None,
                    concurrency=4,
                    token=token,
                    dsh_url="http://127.0.0.1:3080",
                    profile_dir=profiles["deepseek"],
                )
            for summary in (second_claude, second_codex, second_deepseek):
                assert summary["conversationsTotal"] == 1
                assert summary["imported"] == 0
                assert summary["failed"] == 0
    finally:
        server.should_exit = True
        await serving
        listener.close()

    async with async_session() as session:
        threads = await session.list(Thread)
        assert len(threads) == 3
        assert all(thread.owner_id == owner.id for thread in threads)
        assert all(thread.kind == "native_thread" for thread in threads)
        assert await session.count(ExternalAgentRun) == 3
    assert all(path.read_bytes() == data for path, data in originals.items())


def test_discover_reh_dir_picks_newest_valid_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOMATE_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "empty-home"))
    old = tmp_path / "reh/1.100.0"
    new = tmp_path / "reh/1.143.17232"
    newer = tmp_path / "reh/1.145.100"
    for folder, version in (
        (old, "1.100.0"),
        (new, "1.143.17232"),
        (newer, "1.145.100"),
    ):
        folder.mkdir(parents=True)
        node = folder / "node"
        node.write_text("#!/bin/sh\n")
        node.chmod(0o755)
        (folder / "product.json").write_text(json.dumps({"version": version}))
        (folder / "out").mkdir()
        (folder / "out/server-main.js").touch()
    assert discover_reh_dir() == newer
    (newer / "out/server-main.js").unlink()
    assert discover_reh_dir() == new


def test_current_trace_id_is_none_without_active_span() -> None:
    assert current_trace_id() is None
    error = RunErrorEvent(message="boom", trace_id=current_trace_id())
    assert error.trace_id is None


async def test_habitats_api_always_lists_all_habitat_types(
    in_memory_engine: AsyncEngine,
) -> None:
    user = OctomateConfig(
        auth=auth_config(),
        habitats={"native": NativeHabitatConfig()},
    )
    app = Octomate(config=user)
    owner = await a_user("bob")
    app.dependency_overrides[current_user] = lambda: owner
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://octomate"
    ) as client:
        response = await client.get("/api/habitats")
        assert response.status_code == 200
        rows = response.json()
        assert [(row["name"], row["type"], row["configured"]) for row in rows] == [
            ("native", "native", True),
            ("srt", "srt", False),
            ("sbx", "sbx", False),
        ]


async def test_desktop_telemetry_endpoint_saves_config_and_redacts_secrets(
    in_memory_engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "desktop"
    (root / "config").mkdir(parents=True)
    (root / ".env").write_text("OCTOMATE__AUTH__ACCESS_TOKEN_SALT=keepme\n")
    monkeypatch.setenv("OCTOMATE_DATA_ROOT", str(root))
    monkeypatch.delenv("OCTOMATE_HOME", raising=False)
    monkeypatch.delenv("LOGFIRE_TOKEN", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_HEADERS", raising=False)

    cfg = OctomateConfig(
        auth=auth_config().model_copy(update={"local": LocalAuthConfig(enabled=True)})
    )
    app = Octomate(config=cfg)
    app.connect(
        FastapiTentacle(
            "trunkline",
            app,
            config=FastapiChannelConfig(agents=[]),
            managers=app.managers,
        )
    )
    app.connect(DesktopTentacle("desktop", app, config=DesktopConfig()))
    owner = await a_user("carol")
    app.dependency_overrides[current_user] = lambda: owner
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://octomate"
    ) as client:
        initial = await client.get("/api/desktop/telemetry")
        assert initial.status_code == 200
        assert initial.json()["mode"] == "off"

        saved = await client.put(
            "/api/desktop/telemetry",
            headers={"X-Octomate-Request": "1"},
            json={
                "mode": "otlp",
                "service_name": "octomate-mac",
                "environment": "local",
                "otlp_endpoint": "http://127.0.0.1:4318/v1/traces",
                "otlp_headers": "Authorization=Bearer secret-val",
                "instrument": {
                    "pydantic_ai": True,
                    "httpx": False,
                    "sqlalchemy": False,
                },
            },
        )
        assert saved.status_code == 200
        body = saved.json()
        assert body["mode"] == "otlp"
        assert body["has_otlp_headers"] is True
        assert "secret-val" not in json.dumps(body)
        obs = yaml.safe_load((root / "config/observability.yaml").read_text())
        assert "logfire" not in obs
        assert obs["telemetry"]["exporter"] == {
            "type": "otlp",
            "endpoint": "http://127.0.0.1:4318/v1/traces",
        }
        env_text = (root / ".env").read_text()
        assert "OCTOMATE__AUTH__ACCESS_TOKEN_SALT=keepme" in env_text
        assert "OTEL_EXPORTER_OTLP_HEADERS=Authorization=Bearer secret-val" in env_text
        assert (root / ".env").stat().st_mode & 0o777 == 0o600

        logfire_saved = await client.put(
            "/api/desktop/telemetry",
            headers={"X-Octomate-Request": "1"},
            json={
                "mode": "logfire",
                "service_name": "octomate-mac",
                "environment": "local",
                "base_url": "https://logfire-eu.pydantic.dev/",
                "logfire_token": "pylf_test_secret",
                "instrument": {
                    "pydantic_ai": False,
                    "httpx": False,
                    "sqlalchemy": False,
                },
            },
        )
        assert logfire_saved.status_code == 200
        assert logfire_saved.json()["mode"] == "logfire"
        assert logfire_saved.json()["has_logfire_token"] is True
        obs_lf = yaml.safe_load((root / "config/observability.yaml").read_text())
        assert obs_lf["telemetry"]["exporter"] == {
            "type": "logfire",
            "base_url": "https://logfire-eu.pydantic.dev",
        }

    server_app = Octomate(config=OctomateConfig(auth=auth_config()))
    server_app.connect(
        FastapiTentacle(
            "trunkline",
            server_app,
            config=FastapiChannelConfig(agents=[]),
            managers=server_app.managers,
        )
    )
    assert all(
        getattr(route, "path", "") != "/api/desktop/telemetry"
        for route in server_app.routes
    )
    server_app.dependency_overrides[current_user] = lambda: owner
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=server_app), base_url="http://octomate"
    ) as client:
        assert (await client.get("/api/desktop/telemetry")).status_code == 404

    with pytest.raises(ValidationError, match=r"auth\.local\.enabled"):
        OctomateConfig(
            auth=auth_config(),
            tentacles={"desktop": DesktopConfig()},
        )


async def test_concurrent_forked_codex_rollouts_sharing_turn_id_both_import(
    in_memory_engine: AsyncEngine, tmp_path: Path
) -> None:
    owner = await a_user("dave")
    codex_dir = tmp_path / "codex"
    config = OctomateConfig.model_validate(
        {
            "auth": auth_config().model_dump(mode="python"),
            "tentacles": {
                "codex": {
                    "type": "codex",
                    "host_provider": True,
                    "host_profile": str(codex_dir),
                }
            },
        }
    )
    app = Octomate(config=config)
    app.connect(build_tentacle("codex", config.tentacles["codex"], app))

    parent = codex_dir / "sessions/2026/07/16/rollout-parent.jsonl"
    fork = codex_dir / "sessions/2026/07/16/rollout-fork.jsonl"
    parent.parent.mkdir(parents=True)
    write_rollout(parent)
    raw = parent.read_text()
    # Fork has a new session_id/id in session_meta, but keeps the shared pre-fork turn_id.
    lines = raw.splitlines()
    meta = json.loads(lines[0])
    meta["payload"]["session_id"] = "codex-session-fork"
    meta["payload"]["id"] = "codex-session-fork"
    lines[0] = json.dumps(meta)
    fork.write_text("\n".join(lines) + "\n")

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(32)
    port = listener.getsockname()[1]
    ready = asyncio.Event()

    class ReadyServer(uvicorn.Server):
        async def startup(self, sockets: list[socket.socket] | None = None) -> None:
            await super().startup(sockets)
            ready.set()

    server = ReadyServer(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            lifespan="off",
            ws="websockets-sansio",
            log_level="error",
        )
    )
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    await ready.wait()
    try:
        assert app.auth is not None
        runtime_key = await app.auth.runtime_api_key(
            owner.id, agent_id="desktop", scopes=["hooks"]
        )
        assert runtime_key.bearer is not None
        result = await codex_history.import_sessions(
            base_url=f"http://127.0.0.1:{port}",
            since=None,
            concurrency=4,
            token=runtime_key.bearer.get_secret_value(),
            profile_dir=codex_dir,
        )
        assert result["conversationsTotal"] == 2
        assert result["imported"] == 2
        assert result["failed"] == 0
    finally:
        server.should_exit = True
        await serving
        listener.close()

    async with async_session() as session:
        runs = await session.list(ExternalAgentRun)
        assert len(runs) == 2
        assert {run.native_session_id for run in runs} == {
            "codex-session",
            "codex-session-fork",
        }
        assert len({run.id for run in runs}) == 2
        assert len({run.native_turn_id for run in runs}) == 1


async def test_desktop_server_run_history_import_authenticates_subprocess(
    in_memory_engine: AsyncEngine, tmp_path: Path
) -> None:
    owner = await a_user("eve")
    codex_dir = tmp_path / "codex"
    claude_dir = tmp_path / "claude"
    rollout = codex_dir / "sessions/2026/07/16/rollout-subproc.jsonl"
    rollout.parent.mkdir(parents=True)
    write_rollout(rollout)
    claude_file = claude_dir / "projects/-repo/sess-subproc.jsonl"
    claude_file.parent.mkdir(parents=True)
    claude_file.write_text(
        "".join(
            json.dumps(item) + "\n"
            for item in (
                prompt_record("q", "hello", 1),
                assistant_record("q", 2, [{"type": "text", "text": "reply"}]),
            )
        )
    )

    config = OctomateConfig.model_validate(
        {
            "auth": auth_config()
            .model_copy(update={"local": LocalAuthConfig(enabled=True)})
            .model_dump(mode="python"),
            "tentacles": {
                "codex": {
                    "type": "codex",
                    "host_provider": True,
                    "host_profile": str(codex_dir),
                },
                "claude": {
                    "type": "claude",
                    "host_provider": True,
                    "host_profile": str(claude_dir),
                },
            },
        }
    )
    app = Octomate(config=config)
    for name, tcfg in config.tentacles.items():
        app.connect(build_tentacle(name, tcfg, app))

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(16)
    port = listener.getsockname()[1]
    ready = asyncio.Event()

    class ReadyServer(uvicorn.Server):
        async def startup(self, sockets: list[socket.socket] | None = None) -> None:
            await super().startup(sockets)
            ready.set()

    server = ReadyServer(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            lifespan="off",
            ws="websockets-sansio",
            log_level="error",
        )
    )
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    await ready.wait()

    parent_sock, child_sock = socket.socketpair()
    desktop_server = DesktopServer(
        app,
        child_sock,
        Setup(username=owner.username, agents={"claude", "codex"}, history="all"),
    )
    try:
        await desktop_server.run_history_import(
            f"http://127.0.0.1:{port}",
            owner.id,
            ["claude", "codex"],
            "all",
            {"claude": claude_dir, "codex": codex_dir},
        )
    finally:
        server.should_exit = True
        await serving
        listener.close()
        with parent_sock:
            raw = parent_sock.recv(65536).decode()
    events = [json.loads(line)["importProgress"] for line in raw.splitlines() if line]
    assert events[-1]["done"] is True
    assert events[-1]["conversationsTotal"] == 2
    assert events[-1]["conversationsDone"] == 2
    assert events[-1]["imported"] == 2
    assert events[-1]["messages"] >= 3
    assert events[-1]["failed"] == 0
