---
title: DeepSeek Harness
description: Experimental DeepSeek Harness (dsh) integration for driven runs, native session collection, and runtime commands.
---

:::caution[Experimental]
`type: deepseek` is experimental. It drives and collects sessions, but several features available in `Claude Code` and `Codex` are not implemented yet (see [Current limits](#current-limits)).
:::

`type: deepseek` manages its own `dsh web` child process over HTTP and a multiplexed WebSocket (never attaching to an existing user daemon).

## Configuration

Install `dsh` (`0.2.1-rc.2`) under the server account and configure its models and credentials:

```sh
npm install --global @deepseek-ai/dsh@0.2.1-rc.2
```

Add to `config/tentacles.yaml`:

```yaml
tentacles:
  deepseek:
    type: deepseek
    executable: dsh
    port: 3081                   # child port; native dsh keeps 3080
    dsh_home: ~/.dsh             # shares settings.yaml, .credentials.yaml, sessions, attachments
    permission_mode: workspace-write
    agent_preset: ~
    extra_args: []
    browser_url: ~
    approval_timeout: 3600
    ready_timeout: 60
```

The child launches with a fresh temporary `DSH_HOME`, sharing only `settings.yaml`, `.credentials.yaml`, `sessions`, and `attachments` from `dsh_home` (local plugins, hooks, and MCP servers are isolated). For local session collection, see [Connect Local Agents](/en/get-started/clients/). Full fields: [API Reference → Agents Config](/en/api/config/agents/).

## Driven runs

- Supports live checklists via `todo_write`, live permission mode updates via `/permission`, session title sync, and interactive approval/question cards over the event socket.
- `workspace-write` restricts writes outside the workspace (excluding temp directories), but does **not** restrict reads or external program execution outside the workspace.
- Model and effort are set before each prompt; run instructions are prepended to the prompt text.

## Runtime commands

Command discovery reads the live registry of an existing DSH session:

| Command | Handling |
|---|---|
| `/compact` | Executed by DSH with direct status feedback |
| `/plan`, `/plan off`, `/plan <message>` | Native plan state toggle or immediate recorded run |
| `/permission` | Native control syncing Octomate's stored permission posture |
| `/feedback <text>` | Direct acknowledgement without a model turn |
| `/fork` | Disabled until copied sessions support independent Octomate workspaces |
| Session log export | Disabled (use DSH's web UI) |
| `/goal` | Omitted |

## Native sessions

`octomate deepseek hooks install` connects through the Claude-dialect bridge (`UserPromptSubmit` + `Stop`) while the tail polls the local `dsh` gateway (`octomate configure --dsh-url ...`) and streams events by sequence number. Completed turns settle into the ledger in order; subagent child sessions are currently skipped by the tail.

## Current limits
- **No Octomate MCP tools or Gateway spells** during driven turns (bind projects from `Trunkline`).
- **No Teleport or deferral resume.**
- **No structured output** and **text-only prompts**.
- **No automatic WebSocket reconnect** on a dropped event socket (restart Octomate to recover).
- A `SIGKILL`ed Octomate can leave its `dsh web` child running on port `3081`.
