"""Receive ZCode display journals through the authenticated native stream.

The client owns acquisition and its local journal. This owner restores mirrors
from retained bytes, folds live rows onto the shared nerve, and commits only
complete, durably uploaded terminal snapshots. Display history is read-only.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

from anyio.abc import ObjectSendStream
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from octomate_protocol.stream import (
    STREAM_PROTOCOL,
    StreamEof,
    StreamHello,
    StreamLine,
    StreamSnapshotCursor,
    StreamWelcome,
    client_message_adapter,
)
from octomate_protocol.zcode_history import CompactionHistory
from octomate_protocol.zcode_observe import (
    AssistantText,
    ConversationRow,
    Observation,
    Reasoning,
    ToolCall,
    TurnHeader,
    UserInput,
)
from pydantic import ValidationError
from pydantic_ai.messages import (
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    ModelMessage,
    ModelResponse,
    NativeToolCallPart,
    NativeToolReturnPart,
    PartStartEvent,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.usage import RequestUsage

from octomate.events import RunActivityChangedEvent
from octomate.nerve import Impulse
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.files import FileVariant
from octomate.schemas.thread import ThreadKey
from octomate.schemas.user import UserProfile
from octomate.streaming.files import FileTransferError, FileTransferSlot
from octomate.tentacles.hooks import hook_guard, hook_sender
from octomate.tentacles.locks import SessionLocks
from octomate.tentacles.tailer import NativeTurn

if TYPE_CHECKING:
    from octomate.tentacles.zcode import ZcodeTentacle


@dataclass
class ObservedTurn:
    native: NativeTurn
    start: int
    run_id: str
    messages: dict[int, ModelMessage] = field(default_factory=dict)
    terminal_offset: int | None = None


@dataclass
class ObservedSession:
    conversation: Conversation
    address: ChannelAddress
    sender: UserProfile
    impulses: ObjectSendStream[Impulse]
    catchup_end: int
    rows: dict[int, ConversationRow] = field(default_factory=dict)
    turns: dict[str, ObservedTurn] = field(default_factory=dict)
    recorded: set[str] = field(default_factory=set)
    epoch: str = ""
    cwd: str = ""
    compactions: list[tuple[int, int, CompactionHistory]] = field(default_factory=list)


class ZcodeNativeSessions:
    """Native display history owned by one configured ZCode tentacle."""

    def __init__(self, agent: ZcodeTentacle) -> None:
        self.agent = agent
        self.sessions: dict[str, ObservedSession] = {}
        self.locks = SessionLocks()
        self.turn_locks = SessionLocks()

    @cached_property
    def router(self) -> APIRouter:
        verifier = hook_guard(self.agent.octomate.bearers)
        resolve_sender = hook_sender(self.agent.octomate.users, self.agent.id, verifier)
        router = APIRouter(tags=[self.agent.id], dependencies=[Depends(verifier)])

        @router.get(f"/hooks/{self.agent.id}/observer")
        async def identity(
            sender: UserProfile = Depends(resolve_sender),  # noqa: B008
        ) -> dict[str, str]:
            """Scope the client's journal to the authenticated owner, never a payload user."""
            if sender.user_id is None:
                raise HTTPException(403, "Observation requires a registered owner")
            return {"owner_id": str(sender.user_id)}

        @router.websocket(f"/hooks/{self.agent.id}/stream")
        async def stream(
            websocket: WebSocket,
            # FastAPI dependency injection requires the call in the signature.
            sender: UserProfile = Depends(resolve_sender),  # noqa: B008
        ) -> None:
            await self.stream(websocket, sender)

        return router

    async def stream(self, socket: WebSocket, sender: UserProfile) -> None:
        await socket.accept()
        try:
            hello = client_message_adapter.validate_json(await socket.receive_text())
            if not isinstance(hello, StreamHello) or hello.protocol != STREAM_PROTOCOL:
                raise ValueError("Unsupported native stream handshake")
            await self.agent.authorize_native_session(
                hello.session_id, sender, cwd=hello.cwd
            )
            if sender.user_id is None:
                raise ValueError("Native observation requires an authenticated owner")
            address = ChannelAddress(
                channel_tentacle_id=self.agent.id,
                chat_type="thread",
                chat_id=hello.session_id,
                user_id=sender.channel_user_id,
            )
            async with (
                self.locks.hold(hello.session_id),
                self.agent.driving(hello.session_id, native=True),
                self.agent.nerves.events.publish(address) as impulses,
            ):
                thread = await self.agent.threads.ensure(
                    ThreadKey.model_validate(address), native=True
                )
                conversation = await self.agent.conversations.ensure(
                    thread.id, agent_tentacle_id=self.agent.id, native=True
                )
                state = ObservedSession(
                    conversation,
                    address,
                    sender,
                    impulses,
                    hello.catchup_end,
                    recorded=conversation.native_run_ids,
                    cwd=hello.cwd,
                )
                owner_id = sender.user_id

                async def persist(uploaded: UploadFile, start: int) -> FileVariant:
                    stored = await self.agent.conversations.store_transcript(
                        uploaded,
                        start,
                        conversation=conversation,
                        files=self.agent.files,
                        owner_id=owner_id,
                    )
                    # Settle before acknowledging: an idle source may send no next line.
                    await self.settle(state, slot.offset)
                    return stored

                slot = FileTransferSlot(
                    socket,
                    conversation.id,
                    persist,
                    "zcode-observations.jsonl",
                    "application/jsonl",
                )
                self.sessions[hello.session_id] = state
                try:
                    await self.receive(socket, state, slot)
                finally:
                    await self.settle(state, slot.stored_offset)
                    await slot.close()
                    self.sessions.pop(hello.session_id, None)
        except WebSocketDisconnect:
            return
        except (ValueError, ValidationError, FileTransferError, HTTPException):
            await socket.close(
                code=1008, reason="Invalid or unauthorized ZCode observation stream"
            )

    async def receive(
        self,
        socket: WebSocket,
        state: ObservedSession,
        slot: FileTransferSlot,
    ) -> None:
        conversation = state.conversation
        if conversation.transcript_file_id is not None:
            slot.prefix = await self.agent.files.read(
                conversation.transcript_file_id, owner_id=state.sender.user_id
            )
        state.catchup_end = max(state.catchup_end, len(slot.prefix))
        for line in slot.prefix.splitlines(keepends=True):
            if not line.endswith(b"\n"):
                raise ValueError(
                    "Stored observation journal contains an incomplete line"
                )
            await self.feed(
                state,
                Observation.model_validate_json(line),
                slot.offset,
                slot.offset + len(line),
            )
            slot.offset += len(line)
        slot.stored_offset = len(slot.prefix)
        await self.settle(state, slot.stored_offset)
        await socket.send_text(
            StreamWelcome(
                conversation_id=conversation.id,
                offsets={conversation.id: slot.offset},
                transcript=StreamSnapshotCursor(
                    offset=slot.offset, sha256=hashlib.sha256(slot.prefix).hexdigest()
                ),
            ).model_dump_json()
        )
        expected = slot.offset
        while True:
            message = await slot.receive()
            await self.settle(state, slot.stored_offset)
            if isinstance(message, StreamEof):
                await socket.close()
                return
            if (
                not isinstance(message, StreamLine)
                or message.conversation_id != conversation.id
                or message.start != expected
                or message.visualizations
            ):
                raise ValueError("Invalid observation journal range")
            if message.end != message.start + len(message.line.encode()) + 1:
                raise ValueError(
                    "Observation journal byte count does not match its contents"
                )
            await self.feed(
                state,
                Observation.model_validate_json(message.line),
                message.start,
                message.end,
            )
            expected = message.end

    async def feed(
        self, state: ObservedSession, record: Observation, start: int, end: int
    ) -> None:
        if record.session_id != state.address.chat_id or record.cwd != state.cwd:
            raise ValueError(
                "Observation changed its authenticated session or workspace"
            )
        if record.kind == "snapshot" and record.compactions is not None:
            state.compactions.append((start, end, record.compactions))
        if record.title:
            thread = await self.agent.threads.get(state.conversation.thread_id)
            if thread is None:
                raise ValueError("Observed session lost its thread")
            if thread.title != record.title:
                await self.agent.threads.rename(thread, record.title)
        if record.kind in {"status", "unavailable"}:
            await state.impulses.send(
                Impulse(
                    RunActivityChangedEvent(
                        activity="working",
                        display_text=record.detail
                        or (
                            "ZCode sync delayed; polling history"
                            if record.delayed
                            else None
                        ),
                    ),
                    state.address,
                    replay=record.historical or end <= state.catchup_end,
                )
            )
            return
        if (
            state.epoch
            and state.epoch != record.log_epoch
            and record.kind != "snapshot"
        ):
            raise ValueError("A new ZCode epoch requires a complete snapshot")
        previous = state.rows
        state.rows = {} if record.kind == "snapshot" else dict(previous)
        state.epoch = record.log_epoch
        for row in sorted(record.rows, key=lambda item: item.row_id):
            state.rows[row.row_id] = row
            run_id = f"{self.agent.id}:{record.session_id}:{row.turn_id}"
            if run_id in state.recorded:
                continue
            turn = state.turns.get(row.turn_id)
            if turn is None:
                reserved = await self.agent.conversations.record_external_run(
                    state.conversation,
                    run_id,
                    native_session_id=record.session_id,
                    native_turn_id=row.turn_id,
                    source="zcode-display",
                    cwd=Path(record.cwd),
                    start_offset=start,
                )
                if reserved is None:
                    state.recorded.add(run_id)
                    continue
                native = await NativeTurn.open(
                    run_id=run_id,
                    recorded=state.recorded,
                    conversations=self.agent.conversations,
                    threads=self.agent.threads,
                    locks=self.turn_locks,
                    address=state.address,
                    sender=state.sender,
                    impulses=state.impulses,
                    messages=[],
                    replay=record.historical or end <= state.catchup_end,
                )
                if native is None:
                    continue
                turn = ObservedTurn(native, start, run_id)
                state.turns[row.turn_id] = turn
            if turn.native.replay and not record.historical and end > state.catchup_end:
                await turn.native.caught_up()
            if previous.get(row.row_id) != row or row.row_id not in turn.messages:
                turn.terminal_offset = None
                await self.fold(turn, row)
        for turn_id, turn in state.turns.items():
            turn.messages = {
                key: value for key, value in turn.messages.items() if key in state.rows
            }
            turn.native.messages[:] = [
                value for _, value in sorted(turn.messages.items())
            ]
            retained = {id(message) for message in turn.native.messages}
            turn.native.prompts = {
                key: value
                for key, value in turn.native.prompts.items()
                if id(value) in retained
            }
            headers = [
                row
                for row in state.rows.values()
                if isinstance(row, TurnHeader) and row.turn_id == turn_id
            ]
            if (
                record.kind == "snapshot"
                and headers
                and all(row.state != "running" for row in headers)
            ):
                turn.terminal_offset = end

    async def fold(self, turn: ObservedTurn, row: ConversationRow) -> None:
        timestamp = datetime.fromtimestamp(row.created_at / 1000, UTC)
        if isinstance(row, UserInput):
            if row.row_id not in turn.messages:
                await turn.native.prompt(
                    message_id=row.entity_id or f"{row.turn_id}:{row.row_id}",
                    text=row.text,
                    timestamp=timestamp,
                    actor_kind="human" if row.origin == "realUser" else "system",
                )
                turn.messages[row.row_id] = turn.native.messages[-1]
            return
        if isinstance(row, AssistantText | Reasoning):
            part = (
                TextPart(row.text)
                if isinstance(row, AssistantText)
                else ThinkingPart(row.text)
            )
            turn.messages[row.row_id] = ModelResponse(
                parts=[part],
                timestamp=timestamp,
                model_name=row.model if isinstance(row, AssistantText) else None,
                provider_name="zcode",
            )
            await turn.native.fold([PartStartEvent(index=row.row_id, part=part)])
        elif isinstance(row, ToolCall):
            call = NativeToolCallPart(
                tool_name=row.tool_name,
                args=row.input if isinstance(row.input, dict) else row.input_text,
                tool_call_id=row.tool_call_id,
                provider_name="zcode",
            )
            response = ModelResponse(
                parts=[call], timestamp=timestamp, provider_name="zcode"
            )
            turn.messages[row.row_id] = response
            await turn.native.fold(
                [
                    FunctionToolCallEvent(
                        part=ToolCallPart(
                            tool_name=call.tool_name,
                            args=call.args,
                            tool_call_id=call.tool_call_id,
                        )
                    )
                ]
            )
            if row.status in {"success", "error", "cancelled"}:
                result = NativeToolReturnPart(
                    tool_name=row.tool_name,
                    content=json.dumps(
                        row.output if row.output is not None else row.error,
                        ensure_ascii=False,
                    ),
                    tool_call_id=row.tool_call_id,
                    timestamp=timestamp,
                    provider_name="zcode",
                    outcome="success" if row.status == "success" else "failed",
                )
                response.parts = [call, result]
                await turn.native.fold(
                    [
                        FunctionToolResultEvent(
                            part=ToolReturnPart(
                                tool_name=result.tool_name,
                                content=result.content,
                                tool_call_id=result.tool_call_id,
                                timestamp=timestamp,
                                outcome=result.outcome,
                            )
                        )
                    ]
                )

    async def settle(self, state: ObservedSession, stored_offset: int) -> None:
        while state.compactions and state.compactions[0][1] <= stored_offset:
            start, end, history = state.compactions[0]
            await self.agent.record_compactions(
                state.conversation,
                state.address.chat_id,
                history,
                source="zcode-native-storage",
                start=start,
                end=end,
            )
            state.compactions.pop(0)
        for turn_id, turn in list(state.turns.items()):
            if turn.terminal_offset is None or turn.terminal_offset > stored_offset:
                continue
            rows = sorted(
                (row for row in state.rows.values() if row.turn_id == turn_id),
                key=lambda row: row.row_id,
            )
            header = next(row for row in rows if isinstance(row, TurnHeader))
            answer = "\n\n".join(
                row.text for row in rows if isinstance(row, AssistantText)
            )
            responses = [
                message
                for message in turn.native.messages
                if isinstance(message, ModelResponse)
            ]
            if responses:
                responses[-1].metadata = {
                    "native_status": header.state,
                    "history_source": "zcode-display",
                }
                responses[-1].usage = RequestUsage(
                    output_tokens=header.output_tokens or 0
                )
            async with self.turn_locks.hold(state.address.chat_id):
                run = await self.agent.conversations.record_external_run(
                    state.conversation,
                    turn.run_id,
                    turn.native.messages,
                    native_turn_id=turn_id,
                    native_session_id=state.address.chat_id,
                    source="zcode-display",
                    cwd=Path(state.cwd),
                    start_offset=turn.start,
                    end_offset=turn.terminal_offset,
                    model_name=next(
                        (
                            row.model
                            for row in reversed(rows)
                            if isinstance(row, AssistantText) and row.model
                        ),
                        None,
                    ),
                )
                await turn.native.close(
                    run,
                    run_id=turn.run_id,
                    answer=answer,
                    outcome="failed"
                    if header.state == "failed"
                    else "cancelled"
                    if header.state == "completedInterrupted"
                    else "completed",
                )
            del state.turns[turn_id]
