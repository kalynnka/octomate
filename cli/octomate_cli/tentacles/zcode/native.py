"""Transparent stdio launcher with a separate read-only v4 observer identity.

Client request ids are translated bijectively and restored on responses. Runtime
requests (including approvals), client responses, notifications and cancellation
payloads are passed through. Observer replies and owned subscription notifications
never reach the client. Frames trigger paginated rowsRange reads, so oversized
physical fragments use the same recovery path as ordinary notifications.

session/list has no cursor in the qualified runtime: discovery doubles its limit
until the result fits. Rows are paginated backwards, with epoch/revision checks.
Only a consistent full read becomes a terminal-capable observation snapshot.
"""

from __future__ import annotations

import asyncio
import json
import sys

from octomate_protocol.zcode_observe import ConversationRow, Observation
from pydantic import BaseModel, JsonValue, TypeAdapter
from uuid_utils.compat import uuid7

from octomate_cli.tentacles.zcode.observe import Journal
from octomate_cli.tentacles.zcode.wire import (
    RuntimeCapabilities,
    Subscription,
    WireModel,
    Workspace,
)

rpc_adapter = TypeAdapter(dict[str, JsonValue])


class NativeSession(WireModel):
    session_id: str
    workspace: Workspace
    title: str = ""
    status: str = "idle"


class NativeSessions(BaseModel):
    sessions: list[NativeSession]


class RowsPage(WireModel):
    rows: list[ConversationRow]
    at_log_epoch: str
    at_revision: int
    has_more: bool


class NativeObserver:
    """Own one launched runtime's private RPC calls and source lifecycle."""

    def __init__(self, writer: asyncio.StreamWriter, journal: Journal) -> None:
        self.writer = writer
        self.journal = journal
        self.connection_id = f"octomate:{uuid7()}"
        self.pending: dict[str, asyncio.Future[dict[str, JsonValue]]] = {}
        self.clients: dict[str, str | int] = {}
        self.subscriptions: dict[str, str] = {}
        self.sessions: dict[str, NativeSession] = {}
        self.reads: dict[str, asyncio.Task[None]] = {}
        self.dirty: set[str] = set()
        self.seen: set[str] = set()

    async def call(
        self, method: str, params: dict[str, JsonValue]
    ) -> dict[str, JsonValue]:
        id_ = f"observe:{uuid7()}"
        future: asyncio.Future[dict[str, JsonValue]] = (
            asyncio.get_running_loop().create_future()
        )
        self.pending[id_] = future
        try:
            self.writer.write(
                json.dumps({"id": id_, "method": method, "params": params}).encode()
                + b"\n"
            )
            await self.writer.drain()
            async with asyncio.timeout(30):
                response = await future
            if "error" in response:
                raise ValueError(f"ZCode rejected observer method {method}")
            result = response.get("result")
            if not isinstance(result, dict):
                raise ValueError(f"ZCode returned an invalid result for {method}")
            return result
        finally:
            self.pending.pop(id_, None)

    def client(self, raw: bytes) -> bytes:
        message = rpc_adapter.validate_json(raw)
        id_ = message.get("id")
        if "method" not in message or not isinstance(id_, str | int):
            return raw
        wire_id = f"client:{uuid7()}"
        self.clients[wire_id] = id_
        message["id"] = wire_id
        return json.dumps(message).encode() + b"\n"

    def runtime(self, raw: bytes) -> bytes | None:
        message = rpc_adapter.validate_json(raw)
        id_ = message.get("id")
        if isinstance(id_, str) and "method" not in message and id_ in self.pending:
            future = self.pending[id_]
            if future.done():
                return None
            # Register ownership before the next notification can arrive.
            result = message.get("result")
            if isinstance(result, dict) and "ack" in result:
                try:
                    ack = Subscription.model_validate(result)
                except ValueError:
                    future.set_exception(
                        ValueError("Invalid ZCode subscription acknowledgement")
                    )
                    return None
                self.subscriptions.setdefault(ack.ack.subscription_id, "")
            future.set_result(message)
            return None
        if isinstance(id_, str) and "method" not in message:
            if id_ in self.clients:
                message["id"] = self.clients.pop(id_)
                return json.dumps(message).encode() + b"\n"
            # Late private replies after a timed-out read still stay private.
            if id_.startswith("observe:"):
                return None
        params = message.get("params")
        if message.get("method") == "v4/conversation/frame" and isinstance(
            params, dict
        ):
            subscription = params.get("subscriptionId")
            if isinstance(subscription, str) and subscription in self.subscriptions:
                topic = params.get("topic")
                if isinstance(topic, str) and topic.startswith("conversation/"):
                    id_ = topic.removeprefix("conversation/")
                    if id_ in self.sessions:
                        self.schedule(id_)
                return None
        return raw

    def schedule(self, id_: str) -> None:
        self.dirty.add(id_)
        task = self.reads.get(id_)
        if task is None or task.done():
            if task is not None and task.exception() is not None:
                print(
                    "ZCode observation stopped: journal upload failed",
                    file=sys.stderr,
                    flush=True,
                )
                return
            self.reads[id_] = asyncio.create_task(self.read(id_))

    async def read(self, id_: str) -> None:
        session = self.sessions[id_]
        try:
            while id_ in self.dirty:
                self.dirty.discard(id_)
                await self.history(session)
        except (ValueError, TimeoutError, OSError) as error:
            await self.journal.append(
                Observation(
                    source="app-server",
                    session_id=id_,
                    cwd=session.workspace.workspace_path,
                    kind="unavailable",
                    detail=str(error),
                )
            )

    async def history(self, session: NativeSession) -> None:
        params: dict[str, JsonValue] = {
            "workspace": session.workspace.model_dump(by_alias=True),
            "sessionId": session.session_id,
            "limit": 200,
            "clientMode": "desktop-continuous",
        }
        rows: dict[int, ConversationRow] = {}
        watermark: tuple[str, int] | None = None
        while True:
            page = RowsPage.model_validate(
                await self.call("v4/conversation/rowsRange", params)
            )
            current = (page.at_log_epoch, page.at_revision)
            if watermark is not None and current != watermark:
                raise ValueError(
                    "ZCode history changed during pagination; sync delayed until next read"
                )
            watermark = current
            rows.update((row.row_id, row) for row in page.rows)
            if not page.has_more:
                break
            oldest = min((row.row_id for row in page.rows), default=-1)
            before = params.get("beforeRowId")
            if oldest < 0 or (isinstance(before, int) and oldest >= before):
                raise ValueError("ZCode row pagination did not advance")
            params["beforeRowId"] = oldest
        await self.journal.append(
            Observation(
                source="app-server",
                session_id=session.session_id,
                cwd=session.workspace.workspace_path,
                title=session.title,
                kind="snapshot",
                historical=session.session_id not in self.seen,
                log_epoch=page.at_log_epoch,
                revision=page.at_revision,
                rows=[row for _, row in sorted(rows.items())],
            )
        )

        self.seen.add(session.session_id)

    async def discover(self) -> None:
        try:
            RuntimeCapabilities.model_validate(
                await self.call("runtime/capabilities", {})
            )
            while True:
                await self.refresh()
                await asyncio.sleep(15)
        except (ValueError, TimeoutError, OSError) as error:
            # Losing observation must not terminate the native client's session.
            detail = f"ZCode observation stopped: {type(error).__name__}"
            print(detail, file=sys.stderr, flush=True)
            try:
                for session in self.sessions.values():
                    await self.journal.append(
                        Observation(
                            source="app-server",
                            session_id=session.session_id,
                            cwd=session.workspace.workspace_path,
                            kind="unavailable",
                            detail=detail,
                        )
                    )
            except (ValueError, OSError):
                print(
                    "ZCode observation journal unavailable", file=sys.stderr, flush=True
                )

    async def refresh(self) -> None:
        limit = 200
        while True:
            result = NativeSessions.model_validate(
                await self.call("session/list", {"limit": limit})
            )
            if len(result.sessions) < limit:
                break
            limit *= 2
        self.sessions = {session.session_id: session for session in result.sessions}
        ordered = sorted(
            result.sessions, key=lambda session: session.status != "running"
        )
        selected = {session.session_id for session in ordered[:8]}
        for subscription, id_ in list(self.subscriptions.items()):
            if id_ in selected:
                continue
            await self.call(
                "v4/conversation/unsubscribe",
                {
                    "topic": f"conversation/{id_}",
                    "connectionId": self.connection_id,
                    "subscriptionId": subscription,
                },
            )
            del self.subscriptions[subscription]
        for session in ordered:
            id_ = session.session_id
            if id_ in selected and id_ not in self.subscriptions.values():
                result = Subscription.model_validate(
                    await self.call(
                        "v4/conversation/subscribe",
                        {
                            "topic": f"conversation/{id_}",
                            "connectionId": self.connection_id,
                            "clientMode": "desktop-continuous",
                            "workspace": session.workspace.model_dump(by_alias=True),
                        },
                    )
                )
                self.subscriptions[result.ack.subscription_id] = id_
            self.schedule(id_)
            if id_ not in selected:
                await self.journal.append(
                    Observation(
                        source="app-server",
                        session_id=id_,
                        cwd=session.workspace.workspace_path,
                        kind="status",
                        delayed=True,
                        detail="ZCode sync delayed: history is polled every 15 seconds",
                    )
                )

    async def close(self) -> None:
        for task in self.reads.values():
            task.cancel()
        await asyncio.gather(*self.reads.values(), return_exceptions=True)
        for future in self.pending.values():
            if not future.done():
                future.cancel()


async def serve(command: str, args: list[str], url: str | None, agent: str) -> int:
    """Launch an existing runtime; inherit its environment and preserve native stdio."""
    journal = await Journal.connect(url, agent)
    process = await asyncio.create_subprocess_exec(
        command,
        *args,
        "app-server",
        "--stdio",
        "--surface",
        "terminal",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        limit=64 * 1024 * 1024,
    )
    if process.stdin is None or process.stdout is None:
        raise RuntimeError("ZCode did not expose its stdio pipes")
    observer = NativeObserver(process.stdin, journal)
    reader = asyncio.StreamReader(limit=64 * 1024 * 1024)
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader),
        sys.stdin.buffer,
    )

    async def client_input() -> None:
        if process.stdin is None:
            return
        while raw := await reader.readline():
            process.stdin.write(observer.client(raw))
            await process.stdin.drain()
        process.stdin.close()

    async def runtime_output() -> None:
        if process.stdout is None:
            return
        try:
            while raw := await process.stdout.readline():
                output = observer.runtime(raw)
                if output is not None:
                    sys.stdout.buffer.write(output)
                    sys.stdout.buffer.flush()
        finally:
            discover.cancel()
            input_task.cancel()

    try:
        async with asyncio.TaskGroup() as tasks:
            input_task = tasks.create_task(client_input())
            discover = tasks.create_task(observer.discover())
            tasks.create_task(runtime_output())
        return await process.wait()
    finally:
        await observer.close()
        transport.close()
        if process.returncode is None:
            process.terminate()
            try:
                async with asyncio.timeout(5):
                    await process.wait()
            except TimeoutError:
                process.kill()
                await process.wait()
        await journal.close()
