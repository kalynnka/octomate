"""Inkling's core tools over the authenticated MCP endpoint."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterable, AsyncIterator
from dataclasses import dataclass, field
from typing import cast

from octomate_protocol.gateway import GatewayTool
from pydantic import JsonValue, TypeAdapter
from pydantic_ai import (
    AgentCapability,
    AgentStreamEvent,
    CallDeferred,
    RunContext,
)
from pydantic_ai.capabilities import Toolset
from pydantic_ai.mcp import CallToolFunc, MCPToolset
from pydantic_ai.mcp import ToolResult as McpToolResult
from pydantic_ai.messages import (
    FunctionToolCallEvent,
    FunctionToolResultEvent,
)
from pydantic_ai.toolsets import ApprovalRequiredToolset

from octomate.events import (
    SubagentActivityStatus,
    SubagentSettledEvent,
    SubagentStartedEvent,
)
from octomate.mcp.history import HISTORY_TOOLS
from octomate.mcp.server import history_tool
from octomate.schemas.triage import TELEPORT_DEFER_KIND
from octomate.types.json import JsonObject

json_object_adapter = TypeAdapter(JsonObject)

GATEWAY_TOOLS = frozenset(tool.mcp_name for tool in GatewayTool)
HISTORY_MCP_TOOLS = frozenset(map(history_tool, HISTORY_TOOLS))


@dataclass
class Accomplices:
    """The accomplices one stretch of a run called and has not heard back from."""

    working: list[str] = field(default_factory=list)

    async def watch(
        self, stream: AsyncIterable[AgentStreamEvent]
    ) -> AsyncIterator[AgentStreamEvent]:
        """`stream` with each accomplice's start before its call and its finish
        before its result. One left unanswered finishes with the stretch: cancelled
        with it, or failed."""
        try:
            async for event in stream:
                lifecycle = self.observe(event)
                if lifecycle is not None:
                    # One dynamic-boundary cast: pydantic-ai types the stream as
                    # AgentStreamEvent, consumers match the concrete octomate event.
                    yield cast(AgentStreamEvent, lifecycle)
                yield event
        except (Exception, asyncio.CancelledError) as error:
            cancelled = isinstance(error, asyncio.CancelledError)
            for settled in self.abandon("cancelled" if cancelled else "failed"):
                yield settled
            raise
        for settled in self.abandon("failed"):
            yield settled

    def observe(
        self, event: AgentStreamEvent
    ) -> SubagentStartedEvent | SubagentSettledEvent | None:
        if isinstance(event, FunctionToolResultEvent):
            part = event.part
            if part.tool_call_id not in self.working:
                return None
            self.working.remove(part.tool_call_id)
            return SubagentSettledEvent(
                invocation_id=part.tool_call_id,
                status="completed" if part.outcome == "success" else "failed",
                response=part.model_response_str(),
            )
        if not isinstance(event, FunctionToolCallEvent) or event.part.tool_name not in {
            GatewayTool.COMMISSION.mcp_name,
            GatewayTool.WHISPER.mcp_name,
        }:
            return None
        name = event.part.args_as_dict().get("name")
        if not isinstance(name, str) or not name:
            # The spell refuses a nameless call, so no accomplice starts.
            return None
        self.working.append(event.part.tool_call_id)
        return SubagentStartedEvent(
            invocation_id=event.part.tool_call_id,
            kind="commission"
            if event.part.tool_name == GatewayTool.COMMISSION.mcp_name
            else "whisper",
            name=name,
        )

    def abandon(self, status: SubagentActivityStatus) -> list[AgentStreamEvent]:
        settled = [
            cast(
                AgentStreamEvent,
                SubagentSettledEvent(invocation_id=invocation_id, status=status),
            )
            for invocation_id in self.working
        ]
        self.working.clear()
        return settled


class OctomateTools[DepsT](Toolset[DepsT]):
    """Preserve Inkling's approval, deferral and subagent display behavior over MCP."""

    async def wrap_run_event_stream(
        self,
        ctx: RunContext[DepsT],
        *,
        stream: AsyncIterable[AgentStreamEvent],
    ) -> AsyncIterable[AgentStreamEvent]:
        async for event in Accomplices().watch(stream):
            yield event

    @staticmethod
    async def call[CallDepsT](
        ctx: RunContext[CallDepsT],
        call_tool: CallToolFunc,
        name: str,
        arguments: dict[str, JsonValue],
    ) -> McpToolResult:
        result = await call_tool(
            name,
            arguments,
            metadata={
                "tool_call_id": ctx.tool_call_id,
                "defer_teleport": name == GatewayTool.TELEPORT.mcp_name,
            },
        )
        if name == GatewayTool.TELEPORT.mcp_name:
            metadata = json_object_adapter.validate_python(result)
            if metadata.get("kind") != TELEPORT_DEFER_KIND:
                raise ValueError("The MCP gateway did not return a teleport deferral")
            raise CallDeferred(metadata=metadata)
        return result

    @classmethod
    def capabilities(
        cls: type[OctomateTools[DepsT]], client: MCPToolset[DepsT]
    ) -> list[AgentCapability[DepsT]]:
        """Expose the gateway immediately and defer the other MCP groups."""
        gateway = client.filtered(lambda ctx, tool: tool.name in GATEWAY_TOOLS)
        return [
            cls(
                ApprovalRequiredToolset(
                    gateway,
                    approval_required_func=lambda ctx, tool, arguments: (
                        tool.name == GatewayTool.TELEPORT.mcp_name
                    ),
                ),
                id="gateway",
            ),
            Toolset(
                client.filtered(lambda ctx, tool: tool.name.startswith("projects_")),
                id="projects",
                description="Discover, create, update and promote the user's projects.",
                defer_loading=True,
            ),
            Toolset(
                client.filtered(lambda ctx, tool: tool.name in HISTORY_MCP_TOOLS),
                id="history",
                description="Search and page the current user's conversation history.",
                defer_loading=True,
            ),
            Toolset(
                client.filtered(
                    lambda ctx, tool: (
                        tool.name not in GATEWAY_TOOLS
                        and tool.name not in HISTORY_MCP_TOOLS
                        and not tool.name.startswith("projects_")
                    )
                ),
                id="tentacles",
                description=(
                    "Discover and manage MCP tools, link accounts, install or remove "
                    "skills, and manage artifacts."
                ),
                defer_loading=True,
            ),
        ]
