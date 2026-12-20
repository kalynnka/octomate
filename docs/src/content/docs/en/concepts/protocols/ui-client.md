---
title: UI & Client Protocol
description: Architectural contract for building Web, Desktop, Mobile, or CLI clients on Octomate — transport vs channel identity, auth, ledger-first + live WebSocket Nerve hydration, and sandboxed MCP Apps.
---

This document defines the protocol contract for building user interfaces and external clients (such as `Trunkline`, the planned `Electron` desktop shell, mobile apps, or custom CLIs) against Octomate.

:::note[Static REST API reference postponed]
Endpoints currently mounted under `/api/trunkline/...` are evolving into a generalized public **Client API** (`/api/...`). Static REST docs are intentionally postponed until that contract freezes; inspect the live OpenAPI schema at `/docs` on any running Octomate instance.
:::

## 1. Transport ≠ Channel Identity

```mermaid
flowchart TB
    Web["Trunkline Web"] --> REST["REST + WebSocket Transport"]
    Mobile["Mobile / Custom Client"] --> REST
    Desktop["Desktop App (Planned)"] --> RPC["Local RPC Transport (Planned)"]
    Desktop --> REST
    REST --> ClientChannel["Shared Client Channel Identity"]
    RPC --> ClientChannel
    ClientChannel --> Core["Octomate Core"]
```

Database uniqueness constraints (`Thread`, `UserProfile`) key on `channel_tentacle_id`. Therefore **REST + WebSocket** and any future **local RPC** are transports sharing **one client channel identity** — switching from browser to desktop must keep the user inside the same `Thread` and `Conversation` rather than creating duplicate identities.

## 2. Authentication models

| Client type | Auth mechanism | Write CSRF guard |
|---|---|---|
| Same-origin browser (`Trunkline`) | `HttpOnly`, `SameSite=Strict` session cookies scoped to `/api` | Required header: `X-Octomate-Request: 1` |
| Native companion app / third-party client | OAuth 2.0 browser consent (`auth.oauth_issuer_url`) issuing scoped Bearer tokens (`api:read`, `api:write`) | Bearer auth (no cookies) |
| Local native harness CLI | Personal API key with explicit scopes (`hooks`, `mcp`, `acp`) | Bearer auth |

`api:read` grants thread/message/live observation without mutating state or answering approvals; `api:write` grants turns, interruptions, operations, and approval responses without granting account-security management.

## 3. Ledger-first + Live WebSocket Nerve hydration

Because `Nerves.events` **never buffers events for absent readers**, opening a thread follows a gap-free subscribe-then-hydrate sequence:

1. **Subscribe first over WebSocket:**
   - `/api/trunkline/live?thread_id=<id>&replay=batch` (or `thread_key=<key>`) — thread-level event stream. The server subscribes to the thread topic *before* completing the WebSocket handshake and replays any in-progress run (`replay=false | true | batch`).
   - `/api/trunkline/live/user` — user-topic notifications (thread list updates, title changes, and newly visible threads across all linked channels; no replay).
   - `/api/trunkline/live/activity` — lightweight active-run indicators across threads.
2. **Hydrate durable state over HTTP right after handshake:** fetch the thread list (`GET /api/trunkline/threads`), thread details (`GET /api/trunkline/threads/{thread_id}`), ledger messages, and pending action batches. Completed runs come from HTTP; any run already in flight arrives on the socket without losing deltas between the two calls.
3. **Handle reconnects cleanly:** when a socket drops or lags behind and is closed by the server, re-open the socket and re-fetch the durable ledger for the active thread rather than assuming zero missed deltas.

## 4. Core client capabilities

- **Turns & interruptions:** submit user messages or explicit commands (`POST /api/commands/execute` with idempotent `delivery_id`), and trigger cooperative cancellation via `POST /api/trunkline/threads/{thread_id}/interrupt`.
- **Gateway operations:** query available operations (`GET /api/trunkline/threads/{thread_id}/operations`), browse destinations, and trigger `POST .../teleport` or `POST .../summon`.
- **Approvals & questions:** submit answers once per pending action batch; watch `Nerves.events` to mark cards answered if resolved from another channel.
- **Workspaces, remote files & REH:** browse remote `Habitat` files, inspect Git diffs, and hand off heavy editing to the user's local IDE via `REH` instead of rebuilding a full IDE inside the client.
- **Sandboxed `MCP Apps` & HTML artifacts:** render `McpAppArtifact` and `HtmlArtifact` payloads inside strictly sandboxed frames, scoped exclusively to the authenticated owner.

Ready to build a client? Follow [Build a UI / Client](/en/extend/guides/ui-client/).
