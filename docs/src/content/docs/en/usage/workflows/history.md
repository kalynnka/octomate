---
title: History
description: Search recorded conversations across linked channels and native sessions with indexed English and Chinese full-text search, plus in-thread timeline search.
---

Ask any connected agent to recall an earlier decision, design discussion, or troubleshooting step — whether it happened in `Trunkline`, `Slack`, `Lark / Feishu`, `Discord`, `NapCat`, or a synced local native session.

> Find our discussion about the release checklist, read the surrounding messages, and remind me what was still unfinished.

Octomate indexes visible message text in SQLite FTS5 (`thread_messages_fts`), combining **English Porter stemming** with **indexed Chinese (CJK) segmentation** so both English, Chinese, and mixed queries match reliably.

## Searching from an agent (`history_search`)

1. Give the agent a few distinctive keywords from the topic.
2. Ask it to read surrounding context (`history_read_before` / `history_read_after`) before summarizing — a single search hit is easy to mistake for a final decision without the follow-up messages.
3. If a result cites a message handle (`#msg:<platform_id>`), you can reference that handle directly to ask the agent to inspect earlier or later turns around that exact point.

- **Query tip:** whitespace-separated terms use `AND` semantics — every term must match. Keep queries short and specific, and drop extra words if nothing comes back.
- **Chinese & mixed queries:** CJK phrases are segmented and indexed automatically, so you do not need to insert artificial spaces between Chinese characters.

## Searching inside a long `Thread` (`Trunkline`)

When reading a long conversation yourself in `Trunkline`, use the in-thread timeline search bar (`POST /api/trunkline/threads/{thread_id}/messages/search`) to jump directly to matching prompts or replies — even when older turns have not yet been paginated into the viewport.

## Cross-channel visibility & boundaries

- **Link your profiles:** [link every channel profile](/en/get-started/operations/accounts/#link-channel-profiles) to the same Octomate account so your agents can search across `Trunkline`, IM platforms, and synced native sessions together. Unlinked channel identities only see history recorded under that single identity.
- **Participation rule:** an agent answering you can read recorded threads where at least one of your linked profiles spoke (including other participants' replies in those threads). Merely belonging to a `Group Chat` does **not** expose unrelated group threads you never participated in, and forked history does not retroactively grant participation rights in an unrelated thread.
- **What is indexed:** visible user prompts and assistant replies (`message_text`). File attachments, raw tool call arguments, and private reasoning blocks are excluded from lexical search.

## If an agent cannot find a past conversation

- Verify that the conversation appears in `Trunkline` under your account (for local sessions, see [Sessions → Missing sessions](/en/usage/workflows/sessions/#if-a-local-session-is-missing)).
- Confirm the channel profile where the conversation happened is linked under `Trunkline → Profile`.
- Retry with 1–2 shorter, distinctive keywords from the visible prompt or reply text (not text inside an uploaded file or tool output).
