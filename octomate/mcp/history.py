"""The history tools as MCP: the thread ledger of the person a session speaks
for, served beside the spells.

A family of its own on the one server, mounted under the `history` namespace.
Every return is text and bounded — a page of at most `HISTORY_PAGE_LIMIT`
messages, each clipped to `HISTORY_LINE_CHARS` — because these runtimes have none
of the spill bands that catch an oversized return for Inkling.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Annotated

from fastmcp import FastMCP
from fastmcp.dependencies import Depends
from fastmcp.exceptions import ToolError
from pydantic import Field

from octomate.capabilities.history import HistoryCapability
from octomate.managers.gateway import OctomateSession
from octomate.managers.thread import ThreadManager
from octomate.mcp.base import capability_contract
from octomate.schemas.thread import ChannelActorKind, ThreadMessage

# Each line includes the message identifiers and header as well as its text.
HISTORY_LINE_CHARS = 400
# Messages one call may return. Over it is refused, not clamped: the model asked
# for something it cannot have and should know.
HISTORY_PAGE_LIMIT = 50

HISTORY_RESULT_CONTRACT = (
    f"\n\nReturns text previews, at most {HISTORY_PAGE_LIMIT} messages per call. "
    f"Each formatted line, including identifiers and header, is clipped after "
    f"{HISTORY_LINE_CHARS} characters and marked with an ellipsis when clipped. "
    "Use the leading row id or #msg:<id> handle as message_id for paging. "
    "Before/after tools exclude the anchor and read adjacent messages; they do "
    "not retrieve the clipped remainder of a message. These tools do not expose "
    "a full-message read operation."
)

# The served names, keyed by the capability's own tool names: one instruction
# template renders both, and the namespace the server mounts this family under
# supplies the `history_` half.
HISTORY_TOOL_NAMES: dict[str, str] = {
    "search_thread_history": "search",
    "read_thread_history_before": "read_before",
    "read_thread_history_after": "read_after",
}


def mount_history(
    mcp: FastMCP,
    resolve_session: Callable[[], Awaitable[OctomateSession]],
    thread_manager: ThreadManager,
) -> None:
    """Register the history tools on `mcp`, every call reading as the person the
    session `resolve_session` returns speaks for — a driven turn's user, or the
    registered person a native session's bearer named."""

    async def anchor(session: OctomateSession, handle: str) -> ThreadMessage:
        try:
            return await thread_manager.chat_message(session.user_profile, handle)
        except ValueError as refusal:
            raise ToolError(str(refusal), log_level=logging.INFO) from refusal

    def page(limit: int) -> int:
        if limit > HISTORY_PAGE_LIMIT:
            raise ToolError(
                f"limit {limit} is over the page of {HISTORY_PAGE_LIMIT}; page in "
                "smaller steps."
            )
        return limit

    @mcp.tool(
        name=HISTORY_TOOL_NAMES["search_thread_history"],
        description=capability_contract(HistoryCapability.search_thread_history)
        + HISTORY_RESULT_CONTRACT,
        annotations={"readOnlyHint": True},
    )
    async def search_thread_history(
        query: str,
        actor_kind: ChannelActorKind | None = None,
        limit: Annotated[
            int,
            Field(
                description=f"Maximum messages to return; at most {HISTORY_PAGE_LIMIT}. Larger values are refused."
            ),
        ] = 10,
        # Depends declares injection; FastMCP resolves it separately for each call.
        session: OctomateSession = Depends(resolve_session),  # noqa: B008
    ) -> str:
        try:
            rows = await thread_manager.search_chat_messages(
                session.user_profile, query, actor_kind=actor_kind, limit=page(limit)
            )
        except ValueError as refusal:
            raise ToolError(str(refusal), log_level=logging.INFO) from refusal
        return (
            "\n".join(
                line
                if len(line) <= HISTORY_LINE_CHARS
                else line[:HISTORY_LINE_CHARS] + "…"
                for line in map(str, rows)
            )
            or "(no messages)"
        )

    @mcp.tool(
        name=HISTORY_TOOL_NAMES["read_thread_history_before"],
        description=capability_contract(HistoryCapability.read_thread_history_before)
        + HISTORY_RESULT_CONTRACT,
        annotations={"readOnlyHint": True},
    )
    async def read_thread_history_before(
        message_id: Annotated[
            str,
            Field(
                description="Anchor message's leading row id or #msg:<id> handle, copied from history or a cited message. The anchor itself is excluded."
            ),
        ],
        limit: Annotated[
            int,
            Field(
                description=f"Maximum messages to return; at most {HISTORY_PAGE_LIMIT}. Larger values are refused."
            ),
        ] = 10,
        session: OctomateSession = Depends(resolve_session),  # noqa: B008
    ) -> str:
        found = await anchor(session, message_id)
        rows = await thread_manager.chat_messages_before(
            found.thread_id, found.id, limit=page(limit)
        )
        return (
            "\n".join(
                line
                if len(line) <= HISTORY_LINE_CHARS
                else line[:HISTORY_LINE_CHARS] + "…"
                for line in map(str, rows)
            )
            or "(no messages)"
        )

    @mcp.tool(
        name=HISTORY_TOOL_NAMES["read_thread_history_after"],
        description=capability_contract(HistoryCapability.read_thread_history_after)
        + HISTORY_RESULT_CONTRACT,
        annotations={"readOnlyHint": True},
    )
    async def read_thread_history_after(
        message_id: Annotated[
            str,
            Field(
                description="Anchor message's leading row id or #msg:<id> handle, copied from history or a cited message. The anchor itself is excluded."
            ),
        ],
        limit: Annotated[
            int,
            Field(
                description=f"Maximum messages to return; at most {HISTORY_PAGE_LIMIT}. Larger values are refused."
            ),
        ] = 10,
        session: OctomateSession = Depends(resolve_session),  # noqa: B008
    ) -> str:
        found = await anchor(session, message_id)
        rows = await thread_manager.chat_messages_after(
            found.thread_id, found.id, limit=page(limit)
        )
        return (
            "\n".join(
                line
                if len(line) <= HISTORY_LINE_CHARS
                else line[:HISTORY_LINE_CHARS] + "…"
                for line in map(str, rows)
            )
            or "(no messages)"
        )
