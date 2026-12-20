---
title: Trunkline & Chat
description: Install configured MCP offerings, add custom remote Streamable HTTP endpoints, and complete OAuth authorization in Trunkline or chat.
---

Use `Trunkline`'s **MCP** panel (or an agent conversation) to install an operator-configured offering or connect a custom remote MCP server by URL. Installations are strictly private to your Octomate account — you can maintain separate work and personal accounts for the same provider under distinct namespaces.

## Prerequisites

- **Bearer token endpoints:** require `oauth.encryption_key` on the server.
- **OAuth endpoints:** require both `oauth.encryption_key` and `oauth.callback_base_uri` (reachable from the browser completing sign-in; see [Server & Paths](/en/get-started/config/server/)).

Once those server settings are configured, users can install, authorize, toggle, and remove connections dynamically without editing `tentacles.yaml` or restarting Octomate. All stored tokens and OAuth grants are encrypted at rest with `oauth.encryption_key`.

## Install a configured offering

1. In `Trunkline`, open **MCP → Tentacles**, find the offering, and click **Install** (or click **+ Install MCP** and pick it under **Source**).
2. Confirm the display **Name** and unique personal **Namespace** (pre-filled with the offering's ID such as `github`; optionally add your own domain prefix like `work/github` — **no** domain prefix is added automatically). The offering supplies the endpoint and OAuth client configuration automatically.
3. Click **Install MCP**. Trunkline switches to **Installed**; for OAuth offerings, the authorization dialog opens automatically.

If an expected offering is missing, the operator must configure and enable it in `config/tentacles.yaml` ([Presets & YAML](/en/usage/mcp/presets/)) and restart Octomate.

## Add a custom remote endpoint

1. Open **MCP** and click **+ Install MCP**, leaving **Source** set to **Custom Endpoint**.
2. Enter **Name** (e.g. `Tracker · Work`) and **Namespace** (e.g. `tracker` or with an optional domain prefix such as `work/tracker`).
   - A namespace is either `name` or `domain/name`; each part starts with a lowercase letter, contains only lowercase letters, digits, `_`, or `-` (1–64 chars), must be unique within your account, and has no automatic domain prefix. You can rename it anytime later by clicking its cell under **MCP → Installed**.
3. Enter the server's **Endpoint** (`https://tools.example.com/mcp`) — must be a reachable HTTPS Streamable HTTP URL without embedded credentials, query strings, or fragments.
4. Choose **Authentication**:

| Choice | What to supply |
|---|---|
| **None** | No credentials; the endpoint accepts unauthenticated requests |
| **Bearer token** | Paste a personal bearer token (encrypted and scoped to this installation) |
| **OAuth** | Complete provider browser authorization after installation |

5. Click **Install MCP**. Custom endpoints only connect to remote Streamable HTTP servers — local stdio processes are never spawned. Custom OAuth requires the upstream server to publish OAuth discovery metadata and support dynamic client registration or client metadata documents; providers requiring a manually registered OAuth app must be configured as an operator `type: oauth` tentacle instead.

## Complete OAuth authorization

### In Trunkline

1. In the authorization dialog, pick a **Method** (**Browser** for custom endpoints; configured offerings may also offer **Device code**) and click **Continue**.
2. Finish sign-in and consent on the provider's page. Browser auth opens a new tab (**Open authorization** re-opens it); device auth displays a one-time code to enter after opening the link.
3. Return to `Trunkline` and click **Check status** until the row reads **Ready**. If you closed the dialog early, click **Connect** or **Continue** on that row to resume.

### From a chat conversation

In any linked conversation that supports private delivery (`Trunkline`, `Slack`, `Lark / Feishu`, `Discord`), ask `Inkling`, `Claude Code`, or `Codex`:

> Show the available MCP offerings. Install the GitHub offering for my account as `github_work`, then help me connect it using device authorization.

The agent installs the connection and delivers the authorization URL (and device code) privately via `OAuthFeeler` — never paste credentials into chat. Once you approve access in the browser, tell the agent:

> I've completed GitHub authorization. Check that `github_work` is connected.

*(Note: a standalone local native MCP session has no chat channel to deliver an OAuth link; use `Trunkline` for initial authorization in that case.)*

## Verify the connection

Saving an installation alone does not verify upstream reachability or token scopes. Confirm the row is **Enabled** and **Ready**, then run a small read-only test prompt:

> Use my `tracker_work` connection to list the tasks assigned to me.

See [MCP Proxy](/en/usage/workflows/mcp-proxy/) for cross-channel reuse, pausing, reconnecting, and removing connections.
