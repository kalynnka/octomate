---
title: Siphon & Feelers
description: How ChannelTentacles separate translation (Chromo), transport (Ink), per-thread ordering (Siphon), presentation (Feelers), streaming pipelines, and card callbacks.
---

Every `ChannelTentacle` separates four distinct layers so platform quirks remain localized and rendering errors can never break an agent run:

- **`Chromo`** — pure codec translating platform payloads into core `MessageEvent` / `Segment` schemas and back. Sends nothing and touches no database.
- **`ChannelInk`** — platform transport client (send, edit, upload, download, open DM, list addresses). Makes no content or presentation decisions.
- **`Siphon`** — subscribes to `Nerves.events` for the channel's addresses and dispatches each thread inside its own ordered lane so a slow platform API call on one thread never stalls another.
- **`Feelers`** — the view layer deciding how live runs, replies, artifacts, cards, and OAuth links look on that platform.

In MVC terms: the **model** is the run event stream, segments, ledger, and persisted actions; **Feelers** are the **view**; and the **controller** is the channel's `Siphon` outbound and `ingest` inbound. `Chromo` is strictly a codec.

## The seven Feelers

Every channel instance ships with working plain-text defaults for all seven feelers and overrides only the ones its platform renders richly (`Slack`, `Lark / Feishu`, and `Discord` override nearly all of them):

| Feeler | Renders |
|---|---|
| `timeline` | Streaming run output (thinking, tool calls, answer text, todos, subagents, mid-run notices) |
| `markdown` | Completed non-streaming reply, chunked to platform message limits |
| `segments` | Structured segment replies (text, mentions, images, files, cards, quoted replies) |
| `artifacts` | Saved artifact title, provider, and authenticated viewer link |
| `approvals` | Interactive approval cards for a deferred action batch |
| `ask_questions` | Interactive question cards for a deferred action batch |
| `oauth` | Authorization and profile-linking links — always to a private surface |

:::note[Private-delivery enforcement on `OAuthFeeler`]
`OAuthFeeler.present` is implemented on the base class and resolves the private DM destination itself — redirecting requests originating in a shared room to the caller's DM and raising an error if the platform has no private surface. Channel subclasses only implement `send` and never choose where OAuth links go.
:::

## The `Siphon` and ledger-first delivery

The `Reflex` graph never calls a channel to draw. Instead, each channel opens a single `Siphon` subscription to its own addresses at startup (before accepting inbound traffic) and routes outbound events by kind:

- **Streaming runs (`stream.enabled: true`):** every event from `run_started` to `run_ended` drives the `timeline` feeler.
- **Non-streaming channels (`stream.enabled: false`):** mid-run `Send`s, approval/question cards, artifacts, and OAuth links render as they arrive, while the final answer renders once at the end.
- **Standalone events:** handoff notices, standalone sends, artifacts, OAuth links, and failed-turn notices route directly to their dedicated feelers.

Each thread runs in its own ordered lane. Because `Reflex` writes every visible message row to SQLite **before** publishing its event (carrying the row ID), the `Siphon` back-annotates the rendered platform message ID onto that row. If a platform API call fails, the lane logs the failure and continues — the reply is already durable in the ledger.

`Trunkline`'s siphon subscribes to nothing at the channel level: each browser WebSocket subscribes directly to the specific thread(s) and user topic it watches (even for threads originating on Slack, Lark, Discord, or NapCat).

## The shared timeline pipeline (`feelers/output.py`)

Streaming channels compose six reusable building blocks:

1. **Chunking (`MarkdownChunker`):** splits markdown at the cleanest boundary under platform character limits (e.g., 2,000 chars on Discord): paragraph → line → sentence → whitespace.
2. **Batching (`TextStreamBatcher`):** buffers token deltas using the channel's `stream` settings — flushing immediately on the first chunk, forcing a flush at `max_chars`, holding below `min_chars`, and otherwise flushing on `flush_interval`.
3. **Background flushing (`StreamFlusher`):** maintains one background flush task per stream so slow HTTP edits never stall the event loop; deltas arriving mid-flush coalesce automatically.
4. **Event dispatch (`TimelineState.drive`):** a single `match` loop over outbound stream events (`thinking_*`, `answer_*`, `tool_*`, `todo`, `message_sent`, `oauth_authorization`, `artifact_available`, `present_actions`). Draining the entire stream is mandatory even if one render hook raises, and any final text that never streamed is rendered once as a fallback.
5. **Notice rotation (`begin_entry`):** any hook rendering reply text marks the surface as noticed, and every hook opening a new entry (thinking block, tool call, todo — never a tool result) calls `begin_entry` first, rotating the surface once if a mid-run notice appeared in between. This ensures mid-run messages land cleanly *between* tool cards instead of inside one.
6. **Subagents:** subagent start/end events open nested child timelines automatically.

Internal plumbing tools (`ask_questions`, `send`, `commission`, `whisper`, `teleport`, and the output tool) are intentionally hidden from tool cards.

## How interactive cards come back

When the suspender persists a batch and publishes it on the run stream, the `Siphon` renders approval cards followed by question cards and saves each card's platform message ID onto its `DeferredAction` row. Both `live` and `resume` batches present identically — Feelers never decide how the agent resumes.

Two callback architectures coexist depending on platform constraints:

- **Stateless payload (`Slack` & `Lark / Feishu`):** button/card payloads carry batch IDs, actions, current page, and partial answers; clicks validate the payload and publish one `DeferredActionBatchResponse` once all items are answered.
- **Database-backed lock (`Discord`):** button `custom_id`s carry IDs only and reload the batch from SQLite under a per-batch lock. Approvals survive restarts cleanly; half-typed modal text does not.

In both cases, an already-resolved batch is refused and never resumed twice. The resolution event also publishes outbound so any `Trunkline` tab still displaying the card marks it resolved immediately.

See [API Reference → Feelers](/en/api/tentacles/feelers/) and [Channel Feelers & Gateway](/en/extend/deep-dives/channel-feelers-gateway/).
