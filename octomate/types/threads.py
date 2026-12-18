"""Thread literals shared by the ORM model and schema."""

from __future__ import annotations

from typing import Literal

# Here rather than on either side because the ORM model and the schema both spell these
# out, and a divergence between the two is only found at runtime.

ThreadStatus = Literal["active", "archived"]

# A thread's surface: its `ChatType`, plus the native clients, whose threads are
# ingested rather than driven by a channel.
ThreadKind = Literal["dm", "group", "thread", "native_thread"]

# The user_id a native handoff's *source* address carries — runtime attribution
# for "where this came from". Never a person: a native session's ledger rows are
# attributed to the verified bearer's own profile (`channel_user_id` = username).
NATIVE_CHANNEL_USER_ID = "native"

# How a whole kick ended, after its runs and gateway operations. Deferred means
# awaiting a later continuation.
KickOutcome = Literal["completed", "failed", "cancelled", "deferred", "handed_off"]

ThreadMessageDirection = Literal["inbound", "outbound"]
ChannelActorKind = Literal["human", "agent", "bot", "system"]
MessageBindingKind = Literal[
    "request_source",
    "assistant_reply",
    "assistant_send",
]
