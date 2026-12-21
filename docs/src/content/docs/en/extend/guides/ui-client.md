---
title: Build a UI / Client
description: Practical guide to building a Web, Desktop, Mobile, or custom CLI client against Octomate's HTTP and WebSocket client API.
---

This guide walks through connecting a custom client (Web workbench, desktop shell, mobile app, or CLI tool) to Octomate using the same HTTP and WebSocket surface that powers `Trunkline`.

Read the [UI & Client Protocol](/en/concepts/protocols/ui-client/) first for architectural boundaries (transport vs channel identity and auth scopes).

:::note[Live OpenAPI schema]
Because `/api/trunkline/...` is evolving into a generalized public client API, check `/docs` on a running Octomate server for exact request and response schemas rather than hardcoding unverified payload shapes.
:::

## 1. Authenticate your client

Choose the auth flow matching your client environment:

| Client type | Flow | Headers required on writes |
|---|---|---|
| Same-origin Web app | Cookie session via `/api/auth/login` (scoped to `/api`, `HttpOnly`, `SameSite=Strict`) | `X-Octomate-Request: 1` |
| Native desktop / mobile / third-party client | OAuth 2.0 Authorization Code + PKCE against `auth.oauth_issuer_url` requesting `api:read` and/or `api:write` | `Authorization: Bearer <token>` |

Never store a raw password on disk in native apps; use the OS credential store (Keychain / Credential Manager / Secret Service) for OAuth refresh tokens.

## 2. Bootstrap capabilities and identity

After authenticating, query the server's catalog endpoints to populate your client shell:

- `GET /api/trunkline/profile` — current user profile and linked channel accounts.
- `GET /api/trunkline/agents` — enabled `AgentTentacle`s, models, effort levels, and permission modes.
- `GET /api/trunkline/channels` — enabled `ChannelTentacle`s and their surfaces.
- `GET /api/trunkline/routes` — available agent routing pairs.
- `GET /api/projects` — registered projects (`?enabled=true` filters to active projects for the new-thread picker).

## 3. Subscribe first, then hydrate the ledger

Because `Nerves.events` does not keep history for offline readers, open the WebSocket **before** fetching thread state over HTTP. The server subscribes to the topic prior to completing the WebSocket handshake:

### Active thread stream

1. Open `wss://<host>/api/trunkline/live?thread_id=<uuid>&replay=batch` (or pass `thread_key=<key>`; pass exactly one — naming neither or both closes with WebSocket code `1008`).
   - `replay=batch` delivers the current in-progress run snapshot as a single batch frame before streaming live impulses.
   - `replay=true` replays impulses individually; `replay=false` streams only post-handshake impulses.
2. Once the socket opens, call `GET /api/trunkline/threads/{thread_id}` to fetch durable ledger runs, messages, and any pending deferred action batches.
3. Deduplicate by run ID / message ID when merging HTTP history with live socket impulses.

### User-wide thread list updates

1. Open `wss://<host>/api/trunkline/live/user` to subscribe to `UserTopic(user.id)` (new threads, title changes, and thread-list updates across all linked channels; no replay).
2. Immediately fetch `GET /api/trunkline/threads` to hydrate the sidebar list.
3. Optionally open `wss://<host>/api/trunkline/live/activity` for lightweight active-run indicators across threads.

### Reconnect policy

If a WebSocket closes due to network loss or slow-consumer eviction, do not assume zero missed deltas. Re-open the socket with `replay=batch` and re-fetch `GET /api/trunkline/threads/{thread_id}` to reconcile durable state.

## 4. Drive turns, commands, and interruptions

- **Send a turn:** post to the thread message endpoint using a stable client-generated `delivery_id` so retries stay idempotent.
- **Discover & execute runtime commands:**
  1. `POST /api/commands/catalog` with `agent_id`, `address`, optional `conversation_id`, `refresh`, and `prefix`. Render only standard `CommandDescriptor` fields (`name`, `description`, `argument_hint`, `unavailable_reason`).
  2. `POST /api/commands/execute` with `command_id`, a stable `delivery_id`, and raw `arguments`. Streamed progress arrives on `/api/trunkline/live`; the HTTP response returns a single `CommandOutcomeEvent` for completion tracking (do not duplicate its text in the timeline if live events already rendered it).
- **Interrupt an active run:** `POST /api/trunkline/threads/{thread_id}/interrupt` returns `202 Accepted` and dispatches an `AsleepSignal` to the active `AgentTentacle`. Wait for the terminal event on `/api/trunkline/live` rather than assuming instant halt.

## 5. Handle approvals, Gateway moves, and artifacts

- **Approvals & questions:** render pending batches from thread state or live `DeferredActionBatch` events. Submit the user's decision once; listen for resolution impulses on `/api/trunkline/live` in case the user answered from Slack, Lark, or Discord instead.
- **Gateway operations:** inspect `GET /api/trunkline/threads/{thread_id}/operations` to see which moves (`teleport`, `summon`) are valid for the thread, then invoke `POST /api/trunkline/threads/{thread_id}/teleport` or `POST /api/trunkline/threads/{thread_id}/summon` (`202 Accepted`).
- **Remote files & `REH`:** use the workspace file and diff endpoints to provide read-only browsing and diff review; hand off heavy editing to the user's desktop IDE over `REH` rather than rebuilding an IDE inside your client.
- **Artifacts & `MCP Apps`:** render `HtmlArtifact` and `McpAppArtifact` inside strictly sandboxed `iframe` containers with isolated origins and no shared cookies.

## 6. Reference implementation

Explore `trunkline/src/` in this repository for the reference React 19 client, including its WebSocket store, command palette, approval cards, remote file explorer, diff viewer, and sandboxed artifact host.
