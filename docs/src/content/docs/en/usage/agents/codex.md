---
title: Codex
description: Drive Codex through a shared openai-codex app-server, run Codex commands and skills, render HTML visualizations, and Teleport native sessions.
---

`type: codex` drives `Codex` through one shared `openai-codex` app-server process per tentacle and collects local Codex rollouts via hooks and streaming.

## Configuration

Log in to `Codex` once as the server account, then add it to `config/tentacles.yaml`:

```yaml
tentacles:
  codex:
    type: codex
    permission_mode: user_review   # user_review | auto_review | full_access
    approval_timeout: 3600
    effort: ~                      # none | minimal | low | medium | high | xhigh | max | ultra
    summary: ~                     # auto | concise | detailed | none
    personality: ~                 # none | friendly | pragmatic
    runtime:
      # codex_bin: /opt/bin/codex
      config_overrides: []
```

At startup the app-server reports every non-hidden model and its supported reasoning levels as `<provider>:<model>` (`openai` by default). Updating an external Codex CLI does not update the SDK's bundled binary unless `runtime.codex_bin` points to it. For local hooks and MCP setup, see [Connect Local Agents](/en/get-started/clients/). Full fields: [API Reference → Agents Config](/en/api/config/agents/).

## Driven runs

- One shared app-server handles model discovery, skill discovery, and all driven conversations, enabling `update_plan` for live checklists and refreshing thread titles from Codex after each turn.
- **Native mid-turn Steering (`turn.steer`):** sending a follow-up message from `Trunkline` or any connected chat channel while a Codex turn is active injects the prompt straight into the running turn without aborting it.
- Under `user_review` and `auto_review`, Codex runs with its `workspace_write` sandbox; `full_access` disables sandbox and approval prompts. Changing permission mode updates loaded threads immediately (taking effect on the next turn).
- Local user hooks, plugins, apps, and local MCP servers are switched off for driven runs; Octomate injects one scoped `octomate_driven` HTTP MCP endpoint (`mcp__octomate_driven`) authenticated with a per-user runtime token that rotates cleanly when callers change or credentials expire.

## Runtime commands and skills

| Command | Status | Behavior |
|---|---|---|
| `/approve [review-id]` | Available after auto-review denial | Approves a denied action from the latest run and retries it in a recorded run |
| `/compact` | Available in existing session | Compacts Codex context while preserving visible Octomate history |
| `/plan [on\|off]` | Available in existing session | Toggles Codex planning mode for subsequent turns |
| `/review [branch]` | Available in conversation | Runs Codex's built-in diff review against working tree or target branch |
| `/init` | Available in conversation | Asks Codex to create or update `AGENTS.md` in the workspace |
| `/status` | Always available | Displays conversation settings, last token usage, and ChatGPT account limits without starting a turn |
| `/mcp` | Available in existing session | Lists driven MCP servers, tool/resource counts, and auth state |
| `/reasoning [level]` | Available in conversation | Saves effort selection (same validation as `/effort`) |
| `/fork` | Available after a driven run | Creates an independent thread with copied history, settings, and workspace snapshot |
| `/model`, `/project`, `/task`, `/worktree` | Trunkline UI controls | Open shared Trunkline pickers/composers without starting a run |
| `/local`, `/fast`, `/memories`, `/personality`, `/cloud`, `/ide-context`, `/feedback`, `/pet`, `/side` | Disabled | Runtime-specific or planned features not active here |
| `/goal` | Omitted | Deferred |

Enabled skills in the conversation workspace appear alongside commands once a workspace exists and execute through the standard streamed turn path.

## HTML visualizations and MCP Apps

Driven and native Codex sessions can emit self-contained HTML visualizations (for native capture, set `upload_html_snapshots = true` under `[attachments]` in `~/.config/octomate/config.toml`) rendered inline inside `Trunkline` (and as viewer links on IM channels), persisted for the owner after the run completes. Both driven and native Codex runs also capture standard `MCP Apps` as persisted artifacts for replay in `Trunkline`. See [Artifacts](/en/usage/workflows/artifacts/) and [API Reference → Artifacts Config](/en/api/config/artifacts/).

## Approvals and questions

Command execution approvals, file edits, MCP tool consents, and elicitations surface as interactive Octomate cards routed asynchronously per thread (one waiting conversation never blocks another). Under `auto_review` and `full_access`, approvals stay inside Codex. Pending waits live in process and do not survive a server restart. `gateway_teleport` defaults to Codex's `prompt` approval mode.

## Native sessions and Teleport

`octomate codex hooks install` registers `SessionStart`, `UserPromptSubmit`, `Stop`, `SubagentStart`, and `SubagentStop` (remember to open `/hooks` in Codex and trust them). Rollout files stream over WebSocket and deduplicate committed turns on reconnect. [Teleport](/en/usage/workflows/gateway/#teleport) forks from the latest fully uploaded completed or aborted turn into an independent server thread while leaving the local session untouched.

## Current limits

- **Structured output** uses the turn's output schema with no automatic retry loop.
- **Images in driven prompts** are currently dropped.
