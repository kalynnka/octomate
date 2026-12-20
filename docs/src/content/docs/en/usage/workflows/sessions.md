---
title: Sessions
description: Compare local Native Sessions and server-driven Channel Sessions, switch cleanly between them, and understand turn-ID deduplication.
---

Octomate supports two complementary ways of working — and lets you move between them without losing your history:

- **Native Sessions** — keep working directly in your agent's own CLI, desktop app, or IDE on your local machine while [Hooks + Tailer](/en/get-started/clients/) stream prompts and transcripts into Octomate.
- **Driven Sessions** — start or continue a thread through `Trunkline`, `Slack`, `Lark / Feishu`, `Discord`, or `NapCat`, running the agent on your server inside an isolated `Habitat` and managed workspace.

## Starting work through a channel (Driven Session)

In `Trunkline`, open a new conversation, choose an agent, model, effort, and (if working with files) a `Project` before sending your first prompt. In `Slack`, `Lark / Feishu`, `Discord`, or `NapCat`, message the bot in DM or mention it in a group room.

> Compare these three proposals, point out the operational tradeoffs, and recommend a concrete next step.

You can close the browser tab or lock your phone while the agent runs; return later to inspect the result, browse workspace changes, or answer any pending approval card. Reply in the same thread to continue (including mid-turn **Steer** follow-ups from any connected channel), and open a fresh thread when switching to an unrelated topic.

## Working directly in your local agent (Native Session)

After completing [Connect Local Agents](/en/get-started/clients/), keep using `Claude Code`, `Codex`, or `DeepSeek Harness` in your terminal or IDE as usual.

- Your native session retains all of your local plugins, settings, environment variables, and local working directory.
- Open `Trunkline` to browse collected native conversations alongside driven threads, or ask any agent to search them via [History](/en/usage/workflows/history/).
- Viewing a native session in `Trunkline` is read-only — it does not take control of your local process. To hand off or move that work onto your server, use [Gateway Teleport or Summon](/en/usage/workflows/gateway/).

## Side-by-side comparison

| Aspect | Native Session (local) | Driven Session (server / channel) |
|---|---|---|
| Execution host & files | Your workstation and local filesystem | Your Octomate server and isolated `Habitat` / `Project Volume` |
| Tools & MCPs | Local plugins, local shell, and `Octomate MCP` if installed | Octomate's built-in tools and your configured [MCP Proxy](/en/usage/workflows/mcp-proxy/) connectors |
| Approvals & questions | Answered inside your local agent's UI | Answered in your chat channel or `Trunkline` |
| Continuity | Read-only in `Trunkline`; can **Teleport** onto the server | Persisted per turn; keeps running asynchronously after you leave |

:::note[Local plugins vs server MCP connectors]
Local IDE plugins and machine-local MCP servers are not automatically inherited by server-driven sessions. If a tool you rely on locally is missing in a channel conversation, connect it via [MCP Connectors](/en/usage/mcp/). (Driven `DeepSeek Harness` cannot use `Octomate MCP` tools yet.)
:::

## Switching between Native and Driven sessions

- **Local → Server (`Teleport`):** fork an active native `Claude Code` or `Codex` session — with its latest fully uploaded turn, model, effort, and permissions — into an independent driven thread on your server, leaving the local session untouched.
- **Driven → Local (turn-ID deduplication):** when you resume a driven `Claude Code`, `Codex`, or `DeepSeek` session in its native CLI, Octomate recognizes runtime turn IDs and records **only the newly appended native turns** in the native thread without duplicating previously recorded driven turns. Reconnecting or restarting Octomate preserves this deduplication (it does not move the original channel history out of its channel thread).
  - Driven runs that ended before reporting a runtime turn ID cannot be matched this way and may appear once in native ingest.

## If a local session is missing

A native session used while the server was unreachable is not collected simply by opening `Trunkline`. Once connectivity is restored:

1. Send a fresh prompt in that local session so its hook fires and triggers the tailer.
2. Or backfill an offline `Claude Code` transcript directly from the workstation:

```sh
octomate claude tail --session <session-id> --path /path/to/transcript.jsonl
```

If nothing appears after a fresh prompt, verify `octomate login` (or `cli.toml`) and check the troubleshooting table in [Connect Local Agents](/en/get-started/clients/).
