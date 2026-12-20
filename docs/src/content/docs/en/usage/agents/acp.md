---
title: ACP
description: Expose Octomate's agents over Agent Client Protocol (type acp) or connect any external ACP-compatible harness (type acp_agent).
---

:::note[Work in progress]
`ACP` support is actively evolving. Client-side filesystem/terminal delegation and client-supplied MCP servers are planned next.
:::

Octomate supports `ACP` (Agent Client Protocol) in both directions:

1. **Inbound (`type: acp`)** — expose Octomate's enabled agents over a single ACP WebSocket endpoint so any ACP client can pick models, send prompts, answer approvals, and reopen threads.
2. **Outbound (`type: acp_agent`)** — connect any locally installed ACP-compatible harness as an Octomate agent selectable from `Trunkline`, chat channels, or inbound ACP.

## Inbound ACP server (`type: acp`)

Declare `type: acp` once per deployment in `config/tentacles.yaml`:

```yaml
tentacles:
  acp:
    type: acp
```

1. Enable and authenticate the agents you want to expose (`Claude Code`, `Codex`, `Inkling`, etc.).
2. Authorize an OAuth grant with the `acp` scope (such as `octomate login`), or issue an `acp`-scoped API key in `Trunkline` ([Accounts & Tokens](/en/get-started/operations/accounts/#client-oauth-authorization)).
3. Connect over WebSocket (`WSS` remotely) using Bearer auth per [API Reference → ACP](/en/api/tentacles/acp/). Stdio-only ACP clients require a transport bridge.

Each ACP session maps to an Octomate thread visible in `Trunkline`, runs through the `Reflex` graph, supports live checklist updates, and survives disconnect/reopen (`load` replays ledger messages; `resume` continues without replay). Switching models mid-session preserves thread history while keeping each agent's private model state isolated.

## Outbound ACP harness (`type: acp_agent`)

Connect an installed ACP harness under any unique key (multiple `acp_agent` entries can coexist):

```yaml
tentacles:
  codex_acp:
    type: acp_agent
    provider:
      command: codex-acp
      args: []
      env:
        CODEX_CONFIG: '{"tools.update_plan.enabled":true}'
  trunkline:
    type: trunkline
    agents: [codex_acp]
```

Octomate discovers the harness's models, reasoning levels, and checklist updates at startup, runs prompts in managed workspaces, and supplies Octomate MCP by default (set `gateway: false` if the harness lacks HTTP MCP support).

### Habitat selection for `acp_agent`

Set `habitat:` on an `acp_agent` block to run delegated file and terminal operations inside a configured habitat.

:::caution[SRT isolation relies on client-side delegation]
With `SRT`, the ACP harness itself runs on the host and only delegated filesystem/terminal operations enter the `SRT` boundary. Because ACP cannot verify that a provider never uses built-in local tools, confirm the provider delegates tool execution before relying on `SRT` — otherwise use `native` (harness's own sandbox) or `sbx` (runs the provider inside the microVM).
:::

## Current limits

- Client-supplied MCP servers and client-side filesystem/terminal execution for inbound ACP are not supported yet.
- Media prompts are not advertised over ACP.
