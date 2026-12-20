---
title: Channel Tentacle Protocol
description: Normative contract for ChannelTentacle, Chromo, ChannelInk, Feelers, ChannelAddress metadata, privacy invariants, and Gateway discovery.
---

This document defines the normative contract every `ChannelTentacle` must satisfy. Read [Tentacle Principles](/en/concepts/protocols/principles/) first, and use [Build a Channel Tentacle](/en/extend/guides/channel-tentacle/) for the quick implementation guide.

## Four-part separation

| Component | Base class | Responsibility |
|---|---|---|
| **Config** | `ChannelConfig` | Platform credentials, `agents`, `mention_only`, `stream`, `recap` |
| **Codec** | `Chromo[RawT, MessageT]` | `sip()` inbound payload → `MessageEvent \| None`; `outbound_markdown()` / `outbound_segments()` → chunked platform payloads |
| **Transport** | `ChannelInk[MessageT]` | Platform API I/O (`inspect`, `get_user_profile`, `get_group_name`, `upload_media`, `download_image`, `send_message`, `open_dm`, Gateway address methods) |
| **Presentation** | `Feelers` | Rendering streams, cards, artifacts, and OAuth links from `Siphon` events |

## Class declarations & inbound invariants

Every `ChannelTentacle` declares its platform capabilities upfront on the class:

- **`thread_strategy: ClassVar[ThreadStrategy]`** — `"flat_thread"` when inbound threaded replies continue their thread directly without room triage.
- **`surfaces: ClassVar[ChannelSurfaces]`** — declares `sub_thread` and `direct_message` accurately so `Gateway` knows what spells are legal before running them.
- **`Chromo.sip` invariants:**
  - Set `chat_type` honestly (`"dm"`, `"group"`, or `"thread"`).
  - Set `shared: bool` strictly based on whether **anyone other than the sender** can read that surface — this drives both the mention gate and every privacy check in `Gateway` (`Teleport` refuses shared sources).
  - Populate reply target author `user_id` if the platform provides it so replying to the bot satisfies `mention_only`.
- **Inbound pipeline (`ingest`):** Call `self.ingest(raw)` directly (detached as an async task if the platform enforces strict webhook/socket ack deadlines). Never bypass `ingest`'s redelivery guard, ledger write, or mention gate.

## `ChannelAddress` & Gateway discovery protocol

Gateway routing operates exclusively on `ChannelAddress` (never ad-hoc target wrappers):

- Store display/navigation metadata in `ChannelAddress.metadata` (`name`, `inside`, `barred`, or a channel-specific `AddressMetadata` `TypedDict` subclass — excluded from equality/hashing).
- **`ChannelInk.suggest_addresses(address, source_address)`** — optional lightweight suggestions; never creates chats or posts messages.
- **`ChannelInk.list_addresses(address, inside)`** — lazy one-level destination browsing (`inside=None` for root, or `metadata["inside"]` for a child level). Only list spaces visible to the linked user; mark ineligible places with `metadata["barred"]` explaining why rather than omitting silently.
- **`ChannelInk.prepare_address(address, source_address)`** — authoritative validation before thread creation (checks parent type, requester + bot permissions, and `shared` visibility). Must refuse invalid addresses without opening anything.
- **`ChannelTentacle.start_thread(address, hint)`** — creates a fresh isolated thread at the prepared address. On failure, raise rather than silently reusing an existing conversation.

## Outbound & interactive card invariants

- **Never fabricate events inside `Feelers`.** Render only what `Siphon` delivers from `Nerves.events`.
- **Honor `TimelineState` notice rotation:** hooks that emit reply text mark `noticed`; hooks opening a new entry (`thinking_start`, `tool_start`, `todo`) call `begin_entry()` first so mid-run notices never collide inside a tool card.
- **OAuth privacy lock:** `OAuthFeeler.present` resolves the private DM destination in the base class; subclasses implement `send()` only and never choose the destination.
- **Deferred batch responses:** publish `DeferredActionBatchResponse` to `Nerves.signals` only once a batch is complete; reject clicks on already-resolved batches.

## Capability Matrix template

| Capability | Status | Notes |
|---|---|---|
| Streaming text & chunking | | |
| Thinking, tool cards & checklists | | |
| Interactive approvals & questions | | Payload state vs DB reload |
| Sub-threads & private threads | | |
| Direct messages & OAuth profile linking | | |
| Gateway `list_addresses` & `Teleport` target | | |
| Artifact overviews | | |

Deep-dive: [Channel Feelers & Gateway](/en/extend/deep-dives/channel-feelers-gateway/). API: [API Reference → Base Contracts](/en/api/tentacles/base/).
