"""User-scoped thread history served through MCP.

Search and page visible messages across the caller's linked accounts. Responses
are bounded text previews; model-ledger messages are not exposed.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Annotated

from fastmcp import FastMCP
from fastmcp.dependencies import Depends
from fastmcp.exceptions import ToolError
from fastmcp.server.transforms import Namespace
from pydantic import Field

from octomate.managers.gateway import OctomateSession
from octomate.managers.thread import ThreadManager
from octomate.schemas.thread import ChannelActorKind, ThreadMessage

HISTORY_NAMESPACE = "history"

# Each line includes the message identifiers and header as well as its text.
HISTORY_LINE_CHARS = 400
# Messages one call may return. Over it is refused, not clamped: the model asked
# for something it cannot have and should know.
HISTORY_PAGE_LIMIT = 50

# Inkling keeps its established tool names while MCP serves the shorter names
# under the history namespace.
HISTORY_TOOL_NAMES: dict[str, str] = {
    "search_thread_history": "search",
    "read_thread_history_before": "read_before",
    "read_thread_history_after": "read_after",
}


HISTORY_INSTRUCTION_TEMPLATE = """\
## Searching history

Thread history is what people, bots, and agents visibly said — in this thread, and
in every other thread the person you are answering has spoken in, on any of their
linked accounts. Messages that did not wake you are there too.

- `{search_thread_history}` searches all of it for English terms, requiring every
  term and ranking the best lexical matches first. It accepts an optional actor
  kind. Prefer it when the user refers to what was said, here or elsewhere.
- `{read_thread_history_before}` and `{read_thread_history_after}` page a thread
  around a search hit, or around a `#msg:<id>` handle a brief cited.
"""

HISTORY_TOOLS: tuple[str, ...] = (
    "search_thread_history",
    "read_thread_history_before",
    "read_thread_history_after",
)


def history_instructions(tool_name: Callable[[str], str]) -> str:
    """The history instruction, each tool rendered by the caller's own naming."""
    return HISTORY_INSTRUCTION_TEMPLATE.format(
        **{name: tool_name(name) for name in HISTORY_TOOLS}
    )


def history_mcp(
    resolve_session: Callable[[], Awaitable[OctomateSession]],
    thread_manager: ThreadManager,
) -> FastMCP:
    """Create an MCP server for history, every call reading as the person the
    session `resolve_session` returns speaks for — a driven turn's user, or the
    registered person a native session's bearer named."""
    mcp = FastMCP(HISTORY_NAMESPACE, transforms=[Namespace(HISTORY_NAMESPACE)])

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
        """Find visible thread messages matching every English term in `query`,
        with related word forms matched by stemming, across every thread the person
        you are answering has spoken in — this one, their direct messages, other
        chats, on any of their linked accounts. Optionally restrict to an actor kind
        such as "human", "agent", "bot", or "system". Best lexical match first,
        newest first when scores tie. Use a hit's id to page its local context.

        Returns text previews, at most 50 messages per call.
        Each formatted line, including identifiers and header, is clipped after
        400 characters and marked with an ellipsis when clipped. Use the leading
        row id or #msg:<id> handle as message_id for paging. Before/after tools
        exclude the anchor and read adjacent messages; they do not retrieve the
        clipped remainder of a message. These tools do not expose a full-message
        read operation over MCP.
        """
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
        """The visible thread messages immediately preceding `message_id` in its
        thread, oldest first. `message_id` is a row id or a `#msg:<id>` handle, as
        a search hit or a brief shows it; a message outside this person's history
        is refused. The anchor itself is excluded.

        Returns text previews, at most 50 messages per call.
        Each formatted line, including identifiers and header, is clipped after
        400 characters and marked with an ellipsis when clipped. Use the leading
        row id or #msg:<id> handle as message_id for paging. Paging reads adjacent
        messages, not the clipped remainder of a message. These tools do not
        expose a full-message read operation over MCP.
        """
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
        """The visible thread messages immediately following `message_id` in its
        thread, oldest first. `message_id` is a row id or a `#msg:<id>` handle, as
        a search hit or a brief shows it; a message outside this person's history
        is refused. The anchor itself is excluded.

        Returns text previews, at most 50 messages per call.
        Each formatted line, including identifiers and header, is clipped after
        400 characters and marked with an ellipsis when clipped. Use the leading
        row id or #msg:<id> handle as message_id for paging. Paging reads adjacent
        messages, not the clipped remainder of a message. These tools do not
        expose a full-message read operation over MCP.
        """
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

    return mcp
