---
title: Tentacles Registry
description: Declare Agents, Channels, ACP bridges, and MCP Connectors in config/tentacles.yaml and follow loader rules.
---

Agents, Channels, ACP bridges, and MCP Connectors are all **Tentacles** declared under `tentacles:` in `config/tentacles.yaml`. Each YAML key is the tentacle's permanent ID, and `type` chooses its implementation.

## Minimal registry

Start with one agent and the FastAPI console channel:

```yaml
tentacles:
  claude:
    type: claude
    permission_mode: default
  fastapi:
    type: fastapi
    agents: [claude]
```

Add a separate `type: trunkline` block with `static_dir` after building the web console to serve it from Octomate (omit it in Docker where the separate `trunkline` container serves static files). For `Codex`, use `type: codex` and `permission_mode: user_review`.

## Supported tentacle types

| Kind | `type` values | Guide |
|---|---|---|
| **Agents** | `claude`, `codex`, `deepseek`, `inkling`, `acp_agent` | [Usage → Agents](/en/usage/agents/) |
| **ACP Server** | `acp` | [Usage → ACP](/en/usage/agents/acp/) |
| **Channels** | `fastapi`, `slack`, `lark`, `discord`, `napcat` | [Usage → Channels](/en/usage/channels/) |
| **Web UI** | `trunkline` | [Usage → Trunkline](/en/usage/channels/trunkline/) |
| **MCP Connectors** | `bare`, `oauth`, `oauth_discovery` | [Usage → MCP Connectors](/en/usage/mcp/) |

## Adding a channel or MCP connector

Add another entry under the existing `tentacles:` mapping, binding each channel to one or more enabled agent IDs:

```yaml
  discord:
    type: discord
    agents: [claude]
```

Supply credentials inline in YAML or via `OCTOMATE__TENTACLES__<ID>__<FIELD>` in the environment (delete matching YAML placeholders when using `.env`). The first ID in `agents` handles new conversations by default; additional IDs become available routes.

For MCP presets (such as `GitHub`), see [Presets & YAML](/en/usage/mcp/presets/).

## Loader rules

The configuration loader enforces these invariants at startup:

- **One block per native agent type (`claude`, `codex`, `deepseek`)**, enabled or disabled, because each owns a fixed hook route (`/hooks/<runtime>`).
- **One inbound `acp` block**, enabled or disabled. Outbound `acp_agent` entries require a `provider` and may repeat.
- **IM channels and MCP connectors repeat freely** — two `lark` keys run two independent bots and thread sets.
- **Every IM channel must reference at least one enabled agent.** All invalid references are reported together.
- **`Inkling` requires at least one configured model.** Harness-backed agents discover their own catalogs.
- **Keep tentacle IDs stable.** Stored profiles, threads, and MCP installations record the YAML key; renaming a key does not migrate existing database rows.
- **`enabled` defaults to `true`.** Disabled blocks are still schema-validated at boot, so they must include required fields.

Run the [read-only configuration check](/en/get-started/config/server/#validate-without-starting) after editing `tentacles.yaml`, then restart Octomate. Full field schemas live in [API Reference → Configuration](/en/api/config/).
