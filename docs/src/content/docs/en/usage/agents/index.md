---
title: Agents
description: Compare Octomate's built-in Agent Tentacles, configure Habitats and Routes, and manage models and task checklists.
---

Every `AgentTentacle` speaks the same Octomate contract — run a turn for a conversation, stream live output, bridge approvals and questions, and advertise its model catalog — while preserving each harness's native runtime and login.

## Built-in agents

| Agent | `type` | Runtime | Supported Habitats | Native sessions & Teleport | Best for |
|---|---|---|---|---|---|
| [Claude Code](/en/usage/agents/claude-code/) | `claude` | Claude Agent SDK subprocess | `native`, `srt`, `sbx` | Yes (`hooks` + `tail` + `Teleport`) | Full Claude Code workflows, SRT/SBX habitats, subagents |
| [Codex](/en/usage/agents/codex/) | `codex` | Shared `openai-codex` app-server | `native`, `srt`, `sbx` | Yes (`hooks` + `tail` + `Teleport`) | Codex workflows, skills, HTML visualizations, MCP Apps |
| [DeepSeek Harness](/en/usage/agents/deepseek/) | `deepseek` | Managed `dsh web` child (*Experimental*) | `native`, `sbx` | Yes (via Claude-dialect bridge) | Testing DeepSeek Harness locally and remotely |
| [ACP](/en/usage/agents/acp/) | `acp` / `acp_agent` | Agent Client Protocol (*WIP*) | `native`, `sbx` | Server-driven sessions | Exposing Octomate over ACP or driving any ACP harness |
| [Inkling](/en/usage/agents/inkling/) | `inkling` | In-process `Pydantic AI` | `native`, `srt`, `sbx` | No (server-only) | Generalist assistant, `commission`/`whisper`, durable deferrals |

## Minimal configuration

Declare each agent under `tentacles:` in `config/tentacles.yaml` and include its ID in a channel's `agents:` list:

```yaml
tentacles:
  claude:
    type: claude
    habitat: native            # or srt / sbx declared in config/octomate.yaml
    permission_mode: default
  codex:
    type: codex
    habitat: native
    permission_mode: user_review
  inkling:
    type: inkling
    models:
      - name: anthropic:claude-sonnet-5
```

Every agent accepts:

- `enabled` (default `true`) — toggle the agent without deleting its config.
- `gateway` (default `true`) — set `false` to withhold Gateway routing tools during driven runs.
- `habitat` (default `native`) — names a `Habitat` pool from `config/octomate.yaml`; agents naming the same habitat share one runtime per user.
- `protected_paths` — home-relative credential paths denied across workspace habitats.

Native agent types (`claude`, `codex`, `deepseek`) must use their type as their tentacle ID and are declared once per server; `acp_agent` entries can repeat under distinct keys.

## Routes & runtime model metadata

A **Route** is one `(agent, model)` pair reachable from a channel, paired with runtime-discovered **`ModelMeta`** (human-readable description and supported reasoning `efforts`).

- `Claude Code`, `Codex`, `DeepSeek Harness`, and `ACP` discover their model catalogs and `ModelMeta` automatically from the runtime at startup.
- `Inkling` reads its configured `models:` list from `tentacles.yaml`, with its first entry as the default route.
- A channel exposes every model of every agent bound to it; the first agent in `agents:` handles new conversations by default.

## Task checklists

Ask any supporting agent to track multi-step work as a checklist. `Inkling` persists its own built-in conversation todo list; `Claude Code`, `Codex`, `DeepSeek Harness`, and `ACP` emit native checklist updates rendered across supported [Channels](/en/usage/channels/).

Continue with [Permission Modes](/en/usage/workflows/permissions/) and [Sessions](/en/usage/workflows/sessions/).
