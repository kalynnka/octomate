"""Own ACP session and turn protocol lifetimes."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import ClassVar

import acp
from acp import schema
from acp.connection import StreamDirection, StreamEvent
from acp.utils import notify_model, request_model
from anyio import CancelScope

from octomate.managers.habitat import Interruption
from octomate.tentacles.acp.client import NativeAcpClient, NativeAcpSession
from octomate.tentacles.agent import AgentInk
from octomate.utils import drain_task


@dataclass
class AcpTurn:
    client: NativeAcpClient
    session_id: str
    task: asyncio.Task[schema.PromptResponse]
    sent: asyncio.Event
    cancelled: bool = False

    async def cancel(self) -> None:
        """Send cancellation once, after the prompt has reached the connection."""
        if self.task.done() or self.cancelled:
            return
        sending = asyncio.create_task(self.sent.wait())
        try:
            await asyncio.wait(
                (sending, self.task), return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            sending.cancel()
            await asyncio.gather(sending, return_exceptions=True)
        if self.task.done() or self.cancelled:
            return
        self.cancelled = True
        await notify_model(
            self.client.connection,
            acp.AGENT_METHODS["session_cancel"],
            schema.CancelNotification(session_id=self.session_id),
        )


class AcpInk(AgentInk):
    """Borrow a connection until its session and active prompt have settled."""

    supports_session_fork: ClassVar[bool] = False

    @asynccontextmanager
    async def session(
        self,
        client: NativeAcpClient,
        cwd: str,
        mcp_servers: list[schema.HttpMcpServer],
        session_id: str | None = None,
    ) -> AsyncGenerator[NativeAcpSession]:
        capabilities = client.initialization.agent_capabilities
        if session_id is None:
            native = await client.new_session(
                schema.NewSessionRequest(cwd=cwd, mcp_servers=[*mcp_servers])
            )
        elif capabilities is not None and capabilities.load_session:
            response = await request_model(
                client.connection,
                acp.AGENT_METHODS["session_load"],
                schema.LoadSessionRequest(
                    session_id=session_id, cwd=cwd, mcp_servers=[*mcp_servers]
                ),
                schema.LoadSessionResponse,
            )
            native = NativeAcpSession(client.provider, cwd, session_id, response)
        elif (
            capabilities is not None
            and capabilities.session_capabilities is not None
            and capabilities.session_capabilities.resume is not None
        ):
            resumed = await request_model(
                client.connection,
                acp.AGENT_METHODS["session_resume"],
                schema.ResumeSessionRequest(
                    session_id=session_id, cwd=cwd, mcp_servers=[*mcp_servers]
                ),
                schema.ResumeSessionResponse,
            )
            native = NativeAcpSession(client.provider, cwd, session_id, resumed)
        else:
            raise ValueError("The ACP provider cannot reopen this conversation")
        try:
            yield native
        finally:
            if (
                capabilities is not None
                and capabilities.session_capabilities is not None
                and capabilities.session_capabilities.close is not None
            ):
                with CancelScope(shield=True):
                    await request_model(
                        client.connection,
                        acp.AGENT_METHODS["session_close"],
                        schema.CloseSessionRequest(session_id=native.session_id),
                        schema.CloseSessionResponse,
                    )

    @asynccontextmanager
    async def prompt(
        self,
        client: NativeAcpClient,
        request: schema.PromptRequest,
        interruption: Interruption,
        notify: Callable[[StreamEvent | None], None],
    ) -> AsyncGenerator[asyncio.Task[schema.PromptResponse]]:
        interruption.check()
        sent = asyncio.Event()

        def observe(event: StreamEvent) -> None:
            if (
                event.direction == StreamDirection.OUTGOING
                and event.message.get("method") == "session/prompt"
            ):
                sent.set()
            params = event.message.get("params")
            if (
                event.direction == StreamDirection.INCOMING
                and event.message.get("method") == "session/update"
                and isinstance(params, dict)
                and params.get("sessionId") == request.session_id
            ):
                notify(event)

        client.connection.add_observer(observe)
        task = asyncio.create_task(
            request_model(
                client.connection,
                acp.AGENT_METHODS["session_prompt"],
                request,
                schema.PromptResponse,
            )
        )
        task.add_done_callback(lambda _: notify(None))
        turn = AcpTurn(client, request.session_id, task, sent)
        try:
            async with interruption.handling(turn.cancel):
                yield task
        finally:
            with CancelScope(shield=True):
                await turn.cancel()
                cancelled = await drain_task(task)
            if cancelled:
                raise asyncio.CancelledError
