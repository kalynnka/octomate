"""Reuse the ACP SDK's duplex RPC engine with ZCode's NDJSON envelope."""

from acp.task import MessageSender
from pydantic import JsonValue


class ZcodeSender(MessageSender):
    """ZCode rejects the JSON-RPC version member in its strict wire schema."""

    async def send(self, payload: dict[str, JsonValue]) -> None:
        await super().send(
            {key: value for key, value in payload.items() if key != "jsonrpc"}
        )
