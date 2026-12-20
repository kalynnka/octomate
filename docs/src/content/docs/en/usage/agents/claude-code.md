---
title: Claude Code
description: Run Claude Code through the Claude Agent SDK inside native, SRT, or SBX Habitats, and collect or Teleport local sessions.
---

`type: claude` drives `Claude Code` through the Claude Agent SDK for server-driven work and collects local sessions via hooks and transcript streaming.

## Configuration

Log in to `Claude Code` once as the server account, then add it to `config/tentacles.yaml`:

```yaml
tentacles:
  claude:
    type: claude
    habitat: native               # or srt / sbx
    permission_mode: default      # SDK permission scale passed verbatim
    max_turns: ~
    approval_timeout: 3600
    instrument: false
```

At startup Octomate queries the bundled SDK CLI for its model catalog and provider, keying routes as `<provider>:<model>` (for example `anthropic:claude-opus-5-5`). For local session collection and MCP tools, follow [Connect Local Agents](/en/get-started/clients/). Full fields: [API Reference → Agents Config](/en/api/config/agents/).

## Driven runs and Habitats

- Driven runs enable Claude's native task/todo tools (rendering live checklists on supported channels) and attach Octomate's in-process MCP tools (`mcp__octomate__<tool>`).
- In `SRT` and `SBX` Habitats, Claude runs inside the isolated boundary with its managed profile and project volume; Octomate collects transcripts from the habitat after each run closes.
- Outside managed habitats, driven commands run inside Claude's native sandbox (unsandboxed retries are blocked) and restrict file tools to the primary project volume and any attached `additional_projects`.
- Native `MCP Apps` triggered during local `Claude Code` sessions are also captured for replay in `Trunkline`.
- One live SDK client serves one conversation sequentially; follow-up messages sent mid-turn from `Trunkline` or any connected chat channel queue on `ThreadCursor` and automatically start the next turn as soon as the current turn completes cleanly. When a thread binds to a project, Octomate relocates the Claude session into the workspace slot before resuming.

:::caution[Claude subscription credentials inside SRT]
Inside `SRT`, Claude Code's harness and its shell commands share one sandbox boundary. Octomate applies native `Read`/`Edit` deny rules to protect `profiles/claude/.credentials.json`, but an approved arbitrary shell command could still access it. Review shell commands carefully, or use `SBX` with its host-side credential vault (which never mounts the `profiles/` volume). See [Habitats & Volumes](/en/concepts/architecture/habitats-and-volumes/).
:::

## Runtime commands

Octomate inspects the host CLI's built-in command catalog in safe mode without starting a turn. Octomate's own `/plan` and `/fork` controls remain available even if native catalog inspection is empty:

| Command | Behavior |
|---|---|
| `/context`, `/compact`, `/clear` | Native SDK execution; direct feedback records on a command receipt without inventing a model run. `/clear` preserves Octomate history and adopts Claude's new session ID. |
| `/plan [on\|off]` | Octomate control saving `plan` or `default` permission mode for future turns. |
| `/fork` | Creates an independent thread and forked Claude session with copied history, settings, and workspace (starts no turn). |
| `/model`, `/effort`, `/permissions`, `/resume` | Disabled as native slash commands — use Octomate's picker, `/effort`, or conversation controls. |
| `/goal` | Omitted. |
| Other advertised commands & skills | Native execution with raw arguments; commands that trigger model work stream through normal history and approvals. |

## Approvals and questions

- **Tool permissions:** the SDK queries Octomate before any tool outside the active permission mode; "Allow for session" persists on the conversation.
- **Questions:** `AskUserQuestion` is intercepted and surfaced as an interactive card (up to 5 choices, single or multi-select).
- Because the SDK client waits in process, pending answers do not survive a server restart (subsequent prompts still resume the session).
- `gateway_teleport` follows Claude's standard MCP permissions without extra double-confirmation.

## Native sessions and Teleport

`octomate claude hooks install` streams prompts, subagent conversations, session titles, and raw transcript bytes so any native session can be [Teleported](/en/usage/workflows/gateway/#teleport) onto the server up to its last completed turn. A dedicated `PreToolUse` hook stamps the active session ID into self-teleport calls. Resuming a driven session locally skips already-recorded driven turns when runtime identity matches.

## Current limits

- **Remote `ssh` block** is parsed with a warning and not yet honored.
- **Structured output** validates once without an automatic retry loop.
- **Images in driven prompts** are currently dropped (text prompts only).
