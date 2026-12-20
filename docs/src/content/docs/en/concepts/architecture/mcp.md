---
title: MCP & OAuth
description: Architecture of Octomate's served MCP server, dynamic upstream MCP Proxy, per-user encrypted OAuth grants, and sandboxed MCP Apps.
---

Octomate plays two MCP roles simultaneously: it **serves** a consistent built-in toolset (`/mcp`) to every agent runtime, and it **proxies** calls to each user's installed external MCP servers without bloating prompt prefixes or leaking raw credentials.

## Unified tool surface across runtimes

- `Claude Code` (driven) receives Octomate tools in process; `Codex` (driven) connects to `/mcp` with a short-lived `mcp`-scoped runtime token; `Inkling` mounts equivalent capabilities in process; native CLI agents connect to `/mcp` via harness-managed OAuth by default (or a user's `mcp`-scoped API key in headless setups).
- HTTP clients identify context through trusted headers set by the integration — never model-chosen arguments:
  - `X-Octomate-Client`: native harness identity (`claude`, `codex`, `deepseek`)
  - `X-Octomate-Conversation`: active driven conversation ID verified against the run's owner

## Dynamic upstream proxying

Rather than eagerly importing every external tool schema into the shared system prompt, Octomate pairs `InstalledMcpProvider` with `ToolSearch` for on-demand discovery and proxied execution:

1. `mcp_list_servers` — lists the user's enabled personal installation namespaces (no automatic domain prefix, e.g. `github` or `work/github`).
2. `mcp_search_tools` / `mcp_list_tools` — searches the persisted catalog by BM25 ranking or regex, or lists tools for one namespace.
3. **`InstalledMcpProvider`** — exposes each enabled installation's tools under `<namespace>_<tool>` (`/` joined as `_`) scoped to the caller, forwarding calls to the cached upstream MCP client using that installation's encrypted credentials.

Upstream clients are pooled per `(user, installation)` and closed on idle timeout (`mcp_pool.idle_timeout`, default 1 hour) or immediately when disabled/uninstalled.

## Per-user OAuth grants & security boundaries

- **Offerings vs installations:** a YAML tentacle defines a deployment-wide offering; each user's installation and OAuth grant is stored separately and encrypted at rest using `oauth.encryption_key`.
- **Private consent delivery:** OAuth URLs and device codes are delivered only over `Trunkline` or a channel's private DM via `OAuthFeeler` (never leaked into model output or group rooms).
- **Endpoint validation:** OAuth MCP connectors require HTTPS public origins; `bare` offerings may point at private local services.

## MCP Apps host architecture

When a proxied MCP tool returns an interactive `MCP App` resource (`octomate/mcp/apps.py`), Octomate persists a typed `McpAppArtifact` owned by the caller and renders it inside a sandboxed viewer frame in `Trunkline` (and posts an authenticated overview link on IM channels).

See [API Reference → MCP & OAuth](/en/api/mcp/).
