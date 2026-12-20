---
title: Channel Feelers & Gateway
description: Customizing streaming timelines, interactive approval/question/OAuth/artifact Feelers, Gateway address discovery and preparation, and UserTopic thread notifications.
---

Once a `ChannelTentacle` sends and receives plain messages, two layers make it feel native on its platform: **`Feelers`** (how runs, approvals, and artifacts render) and **`Gateway` address hooks** (how threads land on or leave the platform).

## 1. Customizing `Feelers`

Assign a custom `Feelers` bundle in your tentacle's `__init__` after `super().__init__(...)`, replacing only the parts your platform renders natively and leaving the rest as defaults.

### Streaming timeline (`TimelineState` & `TimelineFeeler`)

Subclass `TimelineState` and override only the hooks your platform draws:

| Hook | Use for |
|---|---|
| `answer_delta` | Streaming reply text via message edits or stream updates |
| `tool_start` / `tool_end` | Live tool-call status cards or collapsible summaries |
| `todo` | Live checklist updates |
| `answer_segment` | Native media attachments (images, files) |
| `actions_presented` | Flushing buffered text or marking that user input was requested |

Follow three strict invariants when implementing a timeline:

1. **Honor the `noticed` and `begin_entry` contract:** any hook that renders reply text must set `noticed`; any hook that starts a new visual entry must call `begin_entry()` first so earlier streamed text finalizes cleanly.
2. **Pace platform I/O off the drive loop:** wrap outbound edits with `TextStreamBatcher` (configured from `config.stream`) and `StreamFlusher` so slow platform HTTP calls never stall `Nerves.events` consumption.
3. **Keep surfaces alive across `actions_presented`:** a pending approval or question may pause the agent mid-run without closing the turn — keep thinking/answer surfaces open. `actions_presented` is serialized with stream events and cleanup.

Implement `TimelineFeeler.open` to acquire the platform surface and record the resulting message ID on exit.

### Approvals, questions, OAuth, and artifacts

- **`ApprovalFeeler` & `QuestionFeeler`:** override `present` to post interactive cards and return each action's platform message ID. On callback:
  - Choose whether buttons embed compact typed state (Slack, Lark) or carry IDs reloaded from SQLite (Discord).
  - Refuse clicks on any batch that is no longer pending.
  - Build a `DeferredActionBatchResponse` and publish it over `Nerves.signals` to the owning `AgentTentacle` **only when every action in the batch is answered**.
- **`OAuthFeeler`:** subclass and implement `send`; the base class enforces private DM routing so OAuth URLs never land in shared rooms.
- **`ArtifactFeeler`:** keep the text summary or subclass and implement `send` for native link cards. Ownership verification and delivery bookkeeping stay in the base class.
- **`Feelers.present`:** present the graph report events you receive — never synthesize new events inside a feeler. Override only to customize how a `Gateway` move or run error renders.

## 2. `Gateway` destination hooks on `ChannelInk`

`Gateway` uses `ChannelAddress` end to end — no separate target or landing wrapper types exist. Put display-only fields in `ChannelAddress.metadata` (`name`, `inside`, `barred` are shared; extend `AddressMetadata` with a `TypedDict` on a `ChannelAddress` subclass if you need platform fields such as `server`). Metadata is excluded from equality and hashing.

| Hook | Responsibility |
|---|---|
| `ChannelInk.suggest_addresses(address, source_address)` | Optional discovery of likely destinations for the requesting user without creating chats or posting. Cached per session by `Gateway`; execution never requires prior discovery. |
| `ChannelInk.list_addresses(address, inside)` | Progressive one-level browsing (`inside=None` lists top-level containers like servers; subsequent calls pass `metadata["inside"]`). Show only what the linked user can see; set `metadata["barred"]` with a reason instead of silently omitting ineligible destinations. |
| `ChannelInk.prepare_address(address, source_address)` | Validate parent type, requester and bot permissions, and shared visibility; return the platform-verified `ChannelAddress` or refuse without opening a thread. `ChannelTentacle.prepare_address` checks channel ownership and forbids nesting before calling Ink. |
| `ChannelTentacle.start_thread(address, hint)` | Create a brand-new thread at the prepared address and return its final address. The default resolves an empty DM `chat_id` via Ink before calling `start_sub_thread` once. Refuse failures cleanly rather than returning an existing conversation. |

`Gateway` verifies that the destination address belongs to the requester's linked identity via `thread_user_id(profile)` (`Trunkline` uses their registered Octomate identity).

## 3. `UserTopic` & thread-listing notifications

Readers can subscribe to a `ChannelTopic`, a `ThreadTopic`, or a registered user's `UserTopic`:

- Publishers decide authorization and publish separately to each eligible user's `UserTopic`.
- `ThreadManager.publish` emits distinct thread-listing events **only after the database transaction commits**.
- Inherited history does not grant live notifications, and work sub-threads are excluded from thread-listing notifications just as they are from the listing API.

See [Siphon & Feelers](/en/concepts/architecture/siphon-and-feelers/), [API Reference: Feelers](/en/api/tentacles/feelers/), and [API Reference: Nerve & Events](/en/api/nerve/).
