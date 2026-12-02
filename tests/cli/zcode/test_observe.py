"""Journal durability, plugin ownership and transparent native RPC multiplexing."""

import asyncio
import json
import sys
import textwrap
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from octomate_cli.main import app
from octomate_cli.tentacles.zcode import extension
from octomate_cli.tentacles.zcode.adapter import Session, ZcodeAdapter
from octomate_cli.tentacles.zcode.native import NativeObserver, NativeSession
from octomate_cli.tentacles.zcode.observe import Journal
from octomate_cli.tentacles.zcode.wire import StartedEvent
from octomate_protocol.zcode_observe import AssistantText, Observation
from pydantic import JsonValue
from typer.testing import CliRunner


@pytest.fixture
def journal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Journal:
    monkeypatch.setattr(Journal, "start", lambda *args: None)
    return Journal(tmp_path, "ws://localhost/hooks/zcode/stream", None)


async def test_journal_keeps_same_revision_changes_and_survives_reopen(
    journal: Journal,
) -> None:
    for text in ("a", "ab", "ab"):
        await journal.append(
            Observation(
                source="desktop",
                session_id="session",
                cwd="/client",
                kind="rows",
                rows=[
                    AssistantText(
                        kind="assistantText",
                        row_id=1,
                        turn_id="turn",
                        created_at=0,
                        text=text,
                        state="streaming",
                    ),
                ],
            )
        )
    path = next(journal.root.glob("*.jsonl"))
    assert len(path.read_bytes().splitlines()) == 2
    assert path.stat().st_mode & 0o777 == 0o600
    await journal.close()
    reopened = Journal(journal.root, journal.url, None)
    assert len(path.read_bytes().splitlines()) == 2
    await reopened.close()


def test_extension_install_remove_only_owns_octomate_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        extension, "user_config_path", lambda: tmp_path / "client/cli.toml"
    )
    path = tmp_path / "zcode.json"
    original = {
        "plugins": {
            "dirs": ["/other/plugin"],
            "enabledPlugins": {"other": False},
            "options": {"other": {"keep": True}},
        },
        "other": 42,
    }
    path.write_text(json.dumps(original))
    runner = CliRunner()
    for _ in range(2):
        result = runner.invoke(
            app, ["zcode", "extension", "install", "--config-file", str(path)]
        )
        assert result.exit_code == 0, result.output
    root = tmp_path / "client/zcode-extension"
    manifest = json.loads((root / ".zcode-plugin/plugin.json").read_text())
    assert manifest["extension"]["grants"] == ["sessions.read"]
    result = runner.invoke(
        app, ["zcode", "extension", "uninstall", "--config-file", str(path)]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(path.read_text()) == original


async def test_rpc_ids_approval_cancel_and_private_frames(journal: Journal) -> None:
    # A real StreamWriter is supplied by the process; only drain/write are exercised.
    writer = AsyncMock(spec=asyncio.StreamWriter)
    observer = NativeObserver(writer, journal)
    original = {"id": "observe:collision", "method": "initialize", "params": {}}
    forwarded = json.loads(observer.client(json.dumps(original).encode()))
    assert forwarded["id"] != original["id"]
    returned = observer.runtime(
        json.dumps({"id": forwarded["id"], "result": {}}).encode()
    )
    assert returned is not None
    assert json.loads(returned)["id"] == original["id"]
    for message in (
        {
            "id": "approval",
            "method": "permission/request",
            "params": {"sessionId": "s"},
        },
        {"id": "approval", "result": {"approved": True}},
        {"method": "session/cancel", "params": {"sessionId": "s"}},
    ):
        raw = json.dumps(message).encode()
        assert observer.runtime(raw) == raw
        if "method" not in message or "id" not in message:
            assert observer.client(raw) == raw
    future: asyncio.Future[dict[str, JsonValue]] = (
        asyncio.get_running_loop().create_future()
    )
    observer.pending["observe:internal"] = future
    assert observer.runtime(b'{"id":"observe:internal","result":{}}') is None
    assert await future == {"id": "observe:internal", "result": {}}
    observer.subscriptions["mine"] = "s"
    assert (
        observer.runtime(
            b'{"method":"v4/conversation/frame","params":{"subscriptionId":"mine","topic":"conversation/s"}}'
        )
        is None
    )
    raw = b'{"method":"v4/conversation/frame","params":{"subscriptionId":"client","topic":"conversation/s"}}'
    assert observer.runtime(raw) == raw
    await journal.close()


async def test_native_history_pages_and_inconsistent_epoch(journal: Journal) -> None:
    observer = NativeObserver(AsyncMock(spec=asyncio.StreamWriter), journal)
    session = NativeSession.model_validate(
        {
            "sessionId": "s",
            "workspace": {"workspacePath": "/client", "workspaceKey": "client"},
        }
    )
    row = {
        "kind": "assistantText",
        "rowId": 2,
        "turnId": "t",
        "createdAt": 0,
        "text": "latest",
        "state": "complete",
    }
    observer.call = AsyncMock(
        side_effect=[
            {"rows": [row], "atLogEpoch": "e", "atRevision": 1, "hasMore": True},
            {
                "rows": [{**row, "rowId": 1}],
                "atLogEpoch": "e",
                "atRevision": 1,
                "hasMore": False,
            },
        ]
    )
    await observer.history(session)
    record = Observation.model_validate_json(
        next(journal.root.glob("*.jsonl")).read_bytes()
    )
    assert [row.row_id for row in record.rows] == [1, 2]
    assert record.historical
    observer.call = AsyncMock(
        side_effect=[
            {"rows": [row], "atLogEpoch": "e", "atRevision": 1, "hasMore": True},
            {
                "rows": [{**row, "rowId": 1}],
                "atLogEpoch": "new",
                "atRevision": 1,
                "hasMore": False,
            },
        ]
    )
    with pytest.raises(ValueError, match="history changed"):
        await observer.history(session)
    assert len(next(journal.root.glob("*.jsonl")).read_bytes().splitlines()) == 1
    await journal.close()


async def test_acp_metadata_uses_the_v4_product_turn_identity() -> None:
    adapter = ZcodeAdapter()
    adapter.update = AsyncMock()
    session = Session(
        cwd="/client", completion=asyncio.get_running_loop().create_future()
    )
    adapter.sessions["s"] = session
    await adapter.event(
        {
            "type": "turn.started",
            "sessionId": "s",
            "seq": 1,
            "turnId": "runtime-turn",
            "payload": {"messageId": "persistent-trigger"},
        }
    )
    assert session.product_turn_id == "persistent-trigger"
    event = StartedEvent(
        type="turn.started", session_id="s", seq=2, turn_id="runtime-turn"
    )
    info = await adapter.run_info(event, session, "completed")
    assert info.turn_id == "persistent-trigger"


async def test_unchanged_snapshot_restarts_an_expired_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    upload = AsyncMock()
    monkeypatch.setattr(Journal, "upload", upload)
    journal = Journal(tmp_path, "ws://localhost/hooks/zcode/stream", None)
    record = Observation(
        source="desktop", session_id="s", cwd="/client", kind="snapshot"
    )
    await journal.append(record)
    await journal.tasks["s"]
    await journal.append(record)
    await journal.tasks["s"]
    assert upload.await_count == 2
    lines = await asyncio.to_thread(
        lambda: next(tmp_path.glob("*.jsonl")).read_bytes().splitlines()
    )
    assert len(lines) == 1
    await journal.close()


async def test_observer_failure_does_not_fail_the_native_client(
    journal: Journal,
) -> None:
    observer = NativeObserver(AsyncMock(spec=asyncio.StreamWriter), journal)
    observer.call = AsyncMock(side_effect=ValueError("incompatible protocol"))
    await observer.discover()
    request = observer.client(
        b'{"id":7,"method":"session/cancel","params":{"sessionId":"s"}}'
    )
    forwarded = json.loads(request)
    result = observer.runtime(
        json.dumps({"id": forwarded["id"], "result": {}}).encode()
    )
    assert result is not None
    assert json.loads(result)["id"] == 7
    await journal.close()


async def test_wrapper_subprocess_preserves_approval_cancel_eof_and_exit(
    tmp_path: Path,
) -> None:
    runtime = tmp_path / "runtime.py"
    await asyncio.to_thread(
        runtime.write_text,
        textwrap.dedent("""
        import json, sys
        pending = None
        for raw in sys.stdin:
            msg = json.loads(raw)
            method = msg.get('method')
            if method == 'runtime/capabilities':
                print(json.dumps({'id':msg['id'], 'error':{'code':-32601,'message':'unsupported'}}), flush=True)
            elif method == 'session/prompt':
                pending = msg['id']
                print(json.dumps({'id':'approval', 'method':'permission/request', 'params':{'sessionId':'s'}}), flush=True)
            elif msg.get('id') == 'approval':
                print(json.dumps({'id':pending, 'result':{'approved':msg['result']['approved']}}), flush=True)
            elif method == 'session/cancel':
                print(json.dumps({'method':'native/cancelled','params':msg['params']}), flush=True)
        sys.exit(7)
    """),
    )
    launcher = textwrap.dedent(f"""
        import asyncio, sys
        from pathlib import Path
        from octomate_cli.tentacles.zcode.observe import Journal
        from octomate_cli.tentacles.zcode.native import serve
        async def connect(cls, url, agent):
            return Journal(Path({str(tmp_path / "journal")!r}), 'ws://unused', None)
        Journal.connect = classmethod(connect)
        sys.exit(asyncio.run(serve(sys.executable, [{str(runtime)!r}], None, 'zcode')))
    """)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        launcher,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    assert process.stdin is not None
    assert process.stdout is not None
    assert process.stderr is not None
    try:
        async with asyncio.timeout(10):
            process.stdin.write(
                b'{"id":"observe:client","method":"session/prompt","params":{}}\n'
            )
            await process.stdin.drain()
            approval = json.loads(await process.stdout.readline())
            assert approval["id"] == "approval"
            assert approval["method"] == "permission/request"
            process.stdin.write(b'{"id":"approval","result":{"approved":true}}\n')
            await process.stdin.drain()
            assert json.loads(await process.stdout.readline()) == {
                "id": "observe:client",
                "result": {"approved": True},
            }
            process.stdin.write(
                b'{"method":"session/cancel","params":{"sessionId":"s"}}\n'
            )
            await process.stdin.drain()
            assert json.loads(await process.stdout.readline()) == {
                "method": "native/cancelled",
                "params": {"sessionId": "s"},
            }
            process.stdin.close()
            assert await process.wait() == 7
            assert await process.stdout.read() == b""
            assert b"ZCode observation stopped" in await process.stderr.read()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def test_native_discovery_expands_list_and_limits_realtime_subscriptions(
    journal: Journal,
) -> None:
    observer = NativeObserver(AsyncMock(spec=asyncio.StreamWriter), journal)
    sessions: list[JsonValue] = [
        {
            "sessionId": f"s{i}",
            "workspace": {"workspacePath": "/client", "workspaceKey": "client"},
            "status": "running" if i == 200 else "idle",
        }
        for i in range(201)
    ]

    async def reply(method: str, params: dict[str, JsonValue]) -> dict[str, JsonValue]:
        if method == "session/list":
            limit = params["limit"]
            assert isinstance(limit, int)
            return {"sessions": sessions[:limit]}
        return {"ack": {"subscriptionId": str(params["topic"])}}

    observer.call = AsyncMock(side_effect=reply)
    scheduled: list[str] = []
    observer.schedule = lambda id_: scheduled.append(id_)
    await observer.refresh()
    limits = [
        call.args[1]["limit"]
        for call in observer.call.call_args_list
        if call.args[0] == "session/list"
    ]
    assert limits == [200, 400]
    assert len(scheduled) == 201
    assert len(observer.subscriptions) == 8
    assert "s200" in observer.subscriptions.values()
    records = await asyncio.to_thread(
        lambda: [
            Observation.model_validate_json(path.read_bytes())
            for path in journal.root.glob("*.jsonl")
        ]
    )
    assert len(records) == 193
    assert all(record.delayed for record in records)
    await journal.close()
