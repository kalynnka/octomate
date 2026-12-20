---
title: Octomate MCP
description: Bring Octomate's Gateway, Projects, History, Artifacts, Skills, and proxied MCP tools directly into your local and driven agents.
---

`Octomate MCP` (`/mcp`) exposes Octomate's built-in tools and your authorized `MCP Proxy` connectors through one streamable-HTTP MCP server.

## Served tool groups

| Namespace / Group | Tools | Purpose |
|---|---|---|
| **Gateway** | `gateway_inspect`, `gateway_summon`, `gateway_teleport`, `gateway_scheme`, `gateway_send` (plus `gateway_commission` & `gateway_whisper` for `Inkling`) | Cross-agent & cross-channel routing and local-to-server `Teleport` |
| **Projects** | `projects_list`, `projects_get`, `projects_create`, `projects_update`, `projects_promote` | Discover, create, update, or promote persistent `Project Volume`s |
| **History** | `history_search`, `history_read_before`, `history_read_after` | Cross-channel lexical search (English + indexed Chinese) and context reading |
| **Artifacts** | `artifact_create`, `artifact_get`, `artifact_list`, `artifact_search`, `artifact_update`, `artifact_delete` | Upload, search, update, and remove owner-scoped `File` / `HTML` / `MCP App` artifacts |
| **Skills** | `skill_install`, `skill_remove` + FastMCP skill resources | Install, discover, read, and remove user-owned `Skill Pack`s |
| **MCP Proxy & OAuth** | `mcp_list_tentacles`, `mcp_list_servers`, `mcp_list_tools`, `mcp_search_tools`, `mcp_install`, `mcp_uninstall`, `mcp_enable`, `mcp_disable`, `mcp_refresh_catalog`, `oauth_connect`, `oauth_confirm`, `oauth_link_profile` | Manage and search installed upstream MCP servers (regex + ranked query) and private OAuth links |

:::note[Conversation checklists / todos]
Conversation todo tools live directly inside `Inkling` as built-in capabilities rather than on `Octomate MCP`; external harnesses (`Claude Code`, `Codex`, `DeepSeek`, `ACP`) use their own native task checklists.
:::

## Connecting your agent

- **Driven sessions (`Claude Code`, `Codex`, `Inkling`, `ACP`):** Octomate attaches its tools automatically with the calling user's identity — no manual client setup required. (Driven `DeepSeek Harness` does not expose Octomate MCP yet.)
- **Local native sessions:** follow [Connect Local Agents](/en/get-started/clients/) to install the `octomate` MCP entry (`octomate <runtime> mcp install`) and restart the agent.

## Read-only vs write tools

Read-only tools (`gateway_inspect`, `projects_list`, `projects_get`, `history_*`, `artifact_list`/`get`/`search`, `mcp_list_*`, `mcp_search_tools`) are annotated read-only so harnesses like `Codex` can run them without prompting. State-changing actions such as `gateway_teleport`, `gateway_summon`, `projects_create`, `skill_install`, or `mcp_install` follow each harness's normal permission policy.

## Everyday examples

- **Inspect routes:** *"Check Octomate (`gateway_inspect`) and tell me which agents and destinations are available."*
- **Teleport local work to server:** *"Teleport this session to my Trunkline so it keeps running on the server."*
- **Promote a chat workspace:** *"Promote this temporary workspace into a persistent project named `q4-research`."*
- **Search proxied tools:** *"Use `mcp_search_tools` to find my GitHub issue tools and list open issues in `<owner>/<repo>`."*

Under the default OAuth mode, each harness refreshes its own credentials automatically; if a grant is revoked, re-run `claude mcp login octomate`, `codex mcp login octomate`, or `octomate deepseek mcp login`. In `--api-key` mode, update `octomate configure --token ...`, re-run `octomate <runtime> mcp install --api-key` with the original scope, and restart the agent.
