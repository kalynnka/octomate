"""Config location owns tail runtime files; changing its contents leaves tails alone."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
from pathlib import Path
from typing import Literal
from unittest.mock import AsyncMock, Mock

import pytest
from octomate_cli.config import (
    CLISettings,
    cli_settings,
    project_config_path,
    user_config_path,
)
from octomate_cli.main import app
from octomate_cli.streaming import deepseek, files
from octomate_cli.streaming.codex import CodexSessionTail
from octomate_cli.streaming.files import tail_path
from octomate_protocol.stream import (
    StreamFinalize,
    StreamHello,
    StreamLine,
    StreamWelcome,
)
from typer.testing import CliRunner
from uuid_utils.compat import uuid7
from websockets.asyncio.server import ServerConnection, serve

CLIENT_CONFIG = 'url = "https://normal.example"\ntoken = "test-token"\n'
DEBUG_CONFIG = 'url = "http://127.0.0.1:8000"\ntoken = "debug-token"\n'


@pytest.fixture
def client_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    user = user_config_path()
    user.parent.mkdir(parents=True)
    user.write_text(CLIENT_CONFIG)
    project = project_config_path()
    project.parent.mkdir()
    return project


def test_only_user_config_can_enable_extra_uploads(client_config: Path) -> None:
    client_config.write_text(
        DEBUG_CONFIG
        + "[attachments]\nupload_provider_files = true\nupload_html_snapshots = true\n"
    )
    settings = CLISettings()
    assert settings.url == "http://127.0.0.1:8000"
    assert not settings.attachments.upload_provider_files
    assert not settings.attachments.upload_html_snapshots

    user_config_path().write_text(
        CLIENT_CONFIG + "[attachments]\nupload_provider_files = true\n"
    )
    settings = CLISettings()
    assert settings.attachments.upload_provider_files
    assert not settings.attachments.upload_html_snapshots


@pytest.mark.parametrize("agent", ["codex", "deepseek"])
@pytest.mark.parametrize("opt_in", [True, False])
async def test_extra_uploads_require_user_opt_in(
    agent: Literal["codex", "deepseek"],
    opt_in: bool,
    client_config: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = client_config.parent
    transcript = workspace / "session.jsonl"
    setting = (
        "upload_provider_files" if agent == "deepseek" else "upload_html_snapshots"
    )
    if opt_in:
        user_config_path().write_text(
            CLIENT_CONFIG + f"[attachments]\n{setting} = true\n"
        )
    root = uuid7()
    welcome = StreamWelcome(conversation_id=root, offsets={root: 0})
    received: list[str | bytes] = []

    async def server(websocket: ServerConnection) -> None:
        assert not websocket.protocol.extensions
        await websocket.recv()
        await websocket.send(welcome.model_dump_json())
        await websocket.send(StreamFinalize().model_dump_json())
        async for message in websocket:
            received.append(message)
            if isinstance(message, str) and json.loads(message)["type"] == "eof":
                return

    async with asyncio.timeout(5), serve(server, "127.0.0.1", 0) as host:
        url = f"ws://127.0.0.1:{next(iter(host.sockets)).getsockname()[1]}"
        args = (url, "session", transcript, str(workspace), "test-token")
        if agent == "codex":
            source = workspace / "counter.html"
            if opt_in:
                source.write_text("<p>Counter</p>")
            marker = "visualize" + json.dumps({"path": str(source)}) + ""
            payload = {
                "type": "message",
                "role": "assistant",
                "content": [{"text": marker}],
            }
            raw = json.dumps({"type": "response_item", "payload": payload})
            transcript.write_text(raw + "\n")
            assert await files.stream_session(
                *args, spool=workspace / "children.paths", tail_type=CodexSessionTail
            )
            frame = StreamLine.model_validate_json(received[0])
            assert frame.line == raw
            assert bool(frame.visualizations) is opt_in
        else:
            key = "sha256:" + hashlib.sha256(b"doc").hexdigest()
            content = [
                {"type": "image", "mediaType": "image/png", "data": "YWJj"},
                {"type": "file", "attachment": {"attachmentId": key, "bytes": 3}},
            ]
            event = {"seq": 0, "type": "user/message", "data": {"content": content}}
            entry = {"event": event}
            history = Mock(return_value={"cursor": 0, "records": [entry]})
            read = Mock(return_value=b"doc")
            monkeypatch.setattr(deepseek.DshHistoryClient, "snapshot", history)
            monkeypatch.setattr(deepseek.AttachmentBatch, "read", read)
            assert await deepseek.stream_session(*args, "http://localhost:3080")
            frame = StreamLine.model_validate_json(received[0])
            assert json.loads(frame.line) == entry
            assert read.call_count == int(opt_in)
            assert frame.attachment_sizes == ({key: 3} if opt_in else {})
            assert received[1:-1] == ([b"doc"] if opt_in else [])


async def test_deepseek_live_tail_sets_catchup_end_from_initial_snapshot(
    client_config: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = client_config.parent
    transcript = workspace / "session.jsonl"
    root = uuid7()
    welcome = StreamWelcome(conversation_id=root, offsets={root: 0})
    hellos: list[StreamHello] = []

    async def server(websocket: ServerConnection) -> None:
        raw_hello = await websocket.recv()
        assert isinstance(raw_hello, str)
        hellos.append(StreamHello.model_validate_json(raw_hello))
        await websocket.send(welcome.model_dump_json())
        await websocket.send(StreamFinalize().model_dump_json())
        async for message in websocket:
            if isinstance(message, str) and json.loads(message)["type"] == "eof":
                return

    records = [
        {
            "event": {
                "seq": seq,
                "type": "user/message",
                "data": {"content": [{"type": "text", "text": f"hi {seq}"}]},
            }
        }
        for seq in range(5)
    ]
    history = Mock(return_value={"cursor": 4, "records": records})
    monkeypatch.setattr(deepseek.DshHistoryClient, "snapshot", history)

    async with asyncio.timeout(5), serve(server, "127.0.0.1", 0) as host:
        url = f"ws://127.0.0.1:{next(iter(host.sockets)).getsockname()[1]}"
        assert await deepseek.stream_session(
            url,
            "session",
            transcript,
            str(workspace),
            "test-token",
            "http://localhost:3080",
            once=False,
        )

    assert len(hellos) == 1
    assert hellos[0].once is False
    assert hellos[0].catchup_end == 5
    # Initial snapshot is reused by the first pump; only the post-finalize drain polls again.
    assert history.call_count == 2


def test_runtime_scope_is_config_location_not_values(
    client_config: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    user = tail_path("codex", "session")
    settings = CLISettings()
    client_config.write_text(CLIENT_CONFIG)
    project = tail_path("codex", "session")
    assert CLISettings() == settings
    assert project != user

    client_config.write_text(DEBUG_CONFIG)
    assert tail_path("codex", "session") == project
    client_config.write_text(CLIENT_CONFIG)
    assert tail_path("codex", "session") == project

    workspace = tmp_path / "another-workspace"
    (workspace / ".octomate").mkdir(parents=True)
    monkeypatch.chdir(workspace)
    assert tail_path("codex", "session") == user
    project_config_path().write_text(CLIENT_CONFIG)
    assert tail_path("codex", "session") not in {user, project}


def test_runtime_scope_includes_agent_and_session(client_config: Path) -> None:
    assert (
        len(
            {
                tail_path("claude", "session"),
                tail_path("codex", "session"),
                tail_path("deepseek", "session"),
                tail_path("codex", "another-session"),
            }
        )
        == 4
    )


@pytest.mark.parametrize("agent", ["claude", "codex", "deepseek"])
def test_workspace_tail_does_not_share_user_lock_or_spool(
    agent: Literal["claude", "codex", "deepseek"],
    client_config: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    module = deepseek if agent == "deepseek" else files
    streamed = AsyncMock()
    monkeypatch.setattr(module, "run_tail", streamed)
    monkeypatch.setattr(module, "LOCK_GRACE", 0.0)
    monkeypatch.setattr(deepseek, "session_origin", lambda *_: None)
    user = tail_path(agent, "session")
    user_spool = user.with_suffix(".paths")
    user_spool.write_text("user-child.jsonl\n")
    client_config.write_text(CLIENT_CONFIG)
    project = tail_path(agent, "session")
    command = [
        agent,
        "tail",
        "--session",
        "session",
        "--path",
        str(tmp_path / "t.jsonl"),
    ]
    child = tmp_path / "workspace-child.jsonl"
    if agent == "codex":
        command += ["--agent-path", str(child)]
    runner = CliRunner()

    with user.with_suffix(".lock").open("w") as user_lock:
        fcntl.flock(user_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = runner.invoke(app, command)
        assert result.exit_code == 0, result.output
        streamed.assert_awaited_once()
        if agent != "deepseek":
            assert streamed.call_args.kwargs["tail_type"] is (
                CodexSessionTail if agent == "codex" else files.SessionTail
            )
        assert user_spool.read_text() == "user-child.jsonl\n"
        if agent == "codex":
            assert project.with_suffix(".paths").read_text() == f"{child}\n"

        with project.with_suffix(".lock").open("w") as project_lock:
            fcntl.flock(project_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = runner.invoke(app, command)
            assert result.exit_code == 0, result.output
            streamed.assert_awaited_once()

        with user.with_suffix(".lock").open() as probe:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.parametrize("agent", ["claude", "codex", "deepseek"])
def test_running_tail_reconnects_with_its_loaded_config_after_toml_switch(
    agent: Literal["claude", "codex", "deepseek"],
    client_config: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    client_config.write_text(CLIENT_CONFIG)
    transcript = tmp_path / "t.jsonl"
    transcript.touch()
    module = deepseek if agent == "deepseek" else files
    connections: list[tuple[str, str, Path | str | None]] = []

    async def connect(
        url: str,
        session_id: str,
        transcript_path: Path,
        cwd: str,
        token: str,
        source: Path | str | None,
        *,
        tail_type: type[files.SessionTail] = files.SessionTail,
    ) -> bool:
        assert tail_type is (
            CodexSessionTail if agent == "codex" else files.SessionTail
        )
        connections.append((url, token, source))
        if len(connections) == 1:
            await asyncio.to_thread(client_config.write_text, DEBUG_CONFIG)
            cli_settings.cache_clear()
            return False
        return True

    monkeypatch.setattr(module, "stream_session", connect)
    monkeypatch.setattr(module.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(deepseek, "session_origin", lambda *_: None)
    runner = CliRunner()
    result = runner.invoke(
        app, [agent, "tail", "--session", "session", "--path", str(transcript)]
    )
    assert result.exit_code == 0, result.output
    assert len(connections) == 2
    assert connections[0] == connections[1]
    assert connections[0][:2] == (
        f"wss://normal.example/hooks/{agent}/stream",
        "test-token",
    )

    result = runner.invoke(
        app, [agent, "tail", "--session", "fresh-session", "--path", str(transcript)]
    )
    assert result.exit_code == 0, result.output
    assert len(connections) == 3
    assert connections[2][:2] == (
        f"ws://127.0.0.1:8000/hooks/{agent}/stream",
        "debug-token",
    )
