---
title: MCP Connectors
description: Connect external remote MCP servers once per Octomate account using built-in connector types, presets, or Trunkline custom endpoints.
---

MCP Connectors let you authenticate external tool services (`GitHub`, `Linear`, `Slack`, `Lark`, or any remote Streamable HTTP MCP endpoint) **once** in Octomate and share them across every supported local and server-hosted agent via [MCP Proxy](/en/usage/workflows/mcp-proxy/).

## Ownership and trust model

- **Per-account installations:** An operator enabling an MCP tentacle in `tentacles.yaml` only makes the offering available. Each user installs and authorizes their own account under a personal namespace (for example `github` or `work/github` with an optional domain prefix — no automatic prefix is added).
- **Separate namespaces for multiple accounts:** Install the same offering twice with distinct namespaces (`work/github`, `oss/github`) to keep accounts cleanly separated; namespaces can also be renamed inline later.

:::caution[Only authorize through an operator you fully trust]
Bearer tokens and OAuth refresh credentials are stored encrypted at rest in the server database, but the server operator holds both the database and `oauth.encryption_key`. Only connect personal accounts on a server you control or fully trust.
:::

## Built-in connector types

Declare deployment-wide offerings under `tentacles:` in `config/tentacles.yaml`:

| `type` | Connects to | What you configure |
|---|---|---|
| `bare` | Unauthenticated MCP server or shared deployment bearer token | `url` (+ optional `token`) |
| `oauth_discovery` | MCP server advertising OAuth metadata + dynamic registration / client metadata | `url` + server `oauth.encryption_key` & `oauth.callback_base_uri` |
| `oauth` | MCP server requiring a registered OAuth app | `url`, `client_id`, `client_secret`, `scopes`, and `flows` |
| `slack` / `lark` with `mcp: true` | Platform MCP tools acting as the linked user | Channel `mcp: true` + `oauth:` block |

```yaml
tentacles:
  internal_tools:
    type: bare
    url: https://tools.example.com/mcp
  linear:
    type: oauth_discovery
    url: https://mcp.linear.app/mcp
```

## Next steps

- [Presets & YAML](/en/usage/mcp/presets/) — set up the packaged `GitHub` OAuth preset via CLI or YAML.
- [Trunkline & Chat](/en/usage/mcp/manage/) — install offerings, add custom HTTPS endpoints without restarting, and complete OAuth consent.
- [MCP Proxy](/en/usage/workflows/mcp-proxy/) — invoke your connected tools from `Claude Code`, `Codex`, and `Inkling`.
