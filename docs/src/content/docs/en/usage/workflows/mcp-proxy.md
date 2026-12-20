---
title: MCP Proxy
description: Invoke your installed external MCP connectors from any supported agent across channels, search tools dynamically, and pause, reconnect, or remove connections.
---

Once you install and authorize an external MCP service ([MCP Connectors](/en/usage/mcp/) → [Trunkline & Chat](/en/usage/mcp/manage/)), Octomate proxies tool calls to that upstream server under your personal namespace (for example `github` or `work/github`, with no automatic domain prefix) without leaking raw tokens or bloating the agent's prompt prefix.

## Supported agents and cross-channel reuse

- **Supported agents:** `Inkling`, driven `Claude Code`, driven `Codex`, driven `ACP`, and local native agents connected through [Octomate MCP](/en/usage/workflows/octomate-mcp/). (Driven `DeepSeek Harness` cannot invoke proxied MCP connectors yet.)
- **Cross-channel reuse:** [link every chat profile](/en/get-started/operations/accounts/#link-channel-profiles) to the same Octomate account so the exact same namespaces work from `Trunkline`, `Slack`, `Lark / Feishu`, `Discord`, `NapCat`, and your local terminal without reinstalling per channel.

## Everyday requests

Start with a small read-only request to confirm credentials and reachability:

> Use my `github_work` connection to list open pull requests in `<owner>/<repo>`.

When you keep multiple accounts for the same provider (such as `github_work` and `github_personal`), name the namespace explicitly so the agent picks the right installation. Agents discover tools on demand via `mcp_list_servers`, `mcp_search_tools` (supports ranked keywords and regex), and `mcp_list_tools` before calling them.

## Pause, reconnect, or remove a connection

- **Pause / resume:** ask your agent (*"Disable my `tracker_work` connection until I need it again"*) or toggle its status in `Trunkline` → **MCP → Installed**. Disabling closes cached upstream connections while keeping the installation and encrypted credentials intact so you can re-enable later without re-authorizing.
- **Reconnect expired OAuth:** if an upstream token expires or is revoked, open **MCP → Installed** in `Trunkline` and click **Connect** (or **Continue**) to re-authorize, then verify with a read-only prompt.
- **Remove completely:** click **Remove** → **Confirm remove** in **MCP → Installed**. This deletes the installation and stored credentials from Octomate. Note that removing a connection in Octomate does **not** revoke the OAuth app grant on the provider's website — revoke it in the provider's connected-apps settings if you also want to cut off access upstream.

## Troubleshooting unavailable services

1. Open **MCP → Installed** in `Trunkline` and confirm the row is **Enabled** and **Ready** (not disabled or awaiting authorization).
2. If the row is ready but the agent says it cannot see the service, confirm the conversation belongs to the same linked Octomate account and uses one of the supported agents above.
3. Ask the agent to run `mcp_refresh_catalog` if the upstream server recently added or renamed tools.
