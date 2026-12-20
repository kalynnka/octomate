# Octomate 🐙

**English** · [简体中文](README.zh-CN.md)

**Your agents. Your channels. Your workspaces — wherever you need them.**

> *One brain, eight arms, many minds — and a memory of every session, even the ones you ran without it.* 🐙

[Documentation](https://kalynnka.github.io/octomate/en/) ·
[Core Concepts](https://kalynnka.github.io/octomate/en/get-started/core-concepts/) ·
[Quickstart](https://kalynnka.github.io/octomate/en/get-started/quickstart/) ·
[Usage](https://kalynnka.github.io/octomate/en/usage/) ·
[Extend](https://kalynnka.github.io/octomate/en/extend/) ·
[API Reference](https://kalynnka.github.io/octomate/en/api/)

Octomate is a self-hosted hub that connects the AI agents you already use (`Claude Code`, `Codex`, `DeepSeek`, `ACP`, and built-in `Inkling`) across your machine, your server, and your chat channels. Keep your existing terminal and IDE workflow, **Teleport** live local sessions onto your server inside isolated **Habitats**, browse remote files and diffs in **Trunkline**, and stay in sync from Slack, Lark / Feishu, Discord, or NapCat.

## What sets Octomate apart

- **Teleport local tasks to your server.** Start a session in `Claude Code` or `Codex` on your laptop, then `Teleport` its history, model, and permission posture onto your server to keep running asynchronously while leaving your local session untouched.
- **Isolated `Habitat`s for agents, one-click Sandbox IDE for humans.** Every remote run executes inside a `Habitat` backed by user-owned persistent `Project Volume`s (with optional Git `Worktree` mode) and a confined `Sandbox` (`native`, `SRT`, or `SBX`) with isolated credential profiles — while `Trunkline`'s **VS Code** button (`octomate login --ssh`) launches a full **Sandbox IDE** straight inside that isolated sandbox over OAuth WebSocket with zero exposed SSH ports.
- **Remote file browsing, text search & inline diff review without SSH.** Inspect remote `Habitat` directory trees, search workspace text, review Git diffs with inline comments, and browse `Artifacts` / `MCP Apps` directly inside `Trunkline`.
- **Keep your native workflow & unified `History`.** Octomate tails your local sessions read-only into one searchable `History`, streams live progress and approvals to every connected channel, and lets agents `Summon` or `Commission` each other across threads via `Gateway`.
- **Connect MCP tools once, share everywhere.** Wire GitHub, Linear, Slack, or custom remote MCP servers through one per-user `MCP Proxy` shared across both local and server-hosted agents.

## Quick launch

> [!NOTE]
> Early development: APIs and integrations are actively evolving. Octomate currently runs as one server process per deployment (backed by SQLite WAL and local storage). See [Deployment Tiers](https://kalynnka.github.io/octomate/en/get-started/deployment-tiers/) for sizing and roadmap details.

**macOS / Linux CLI:**

```sh
uv tool install octomate-cli
octomate service init --prepare --root ~/.octomate
```

**Docker Compose:**

```sh
git clone https://github.com/kalynnka/octomate.git && cd octomate
docker compose up -d
```

For full walkthroughs (including an agent-ready TL;DR prompt, macOS `LaunchAgent`, Linux `systemd`, Tailscale/Caddy HTTPS, and connecting local `Claude Code` / `Codex` / `DeepSeek` hooks), follow the **[Quickstart](https://kalynnka.github.io/octomate/en/get-started/quickstart/)** and **[Connect Local Agents](https://kalynnka.github.io/octomate/en/get-started/clients/)**.

## Supported integrations

| Category | Built-in support |
|---|---|
| **Agents** | [Claude Code](https://kalynnka.github.io/octomate/en/usage/agents/claude-code/), [Codex](https://kalynnka.github.io/octomate/en/usage/agents/codex/), [DeepSeek Harness](https://kalynnka.github.io/octomate/en/usage/agents/deepseek/), [ACP](https://kalynnka.github.io/octomate/en/usage/agents/acp/), [Inkling](https://kalynnka.github.io/octomate/en/usage/agents/inkling/) |
| **Channels** | [Trunkline](https://kalynnka.github.io/octomate/en/usage/channels/trunkline/) (Web console), [Slack](https://kalynnka.github.io/octomate/en/usage/channels/slack/), [Lark / Feishu](https://kalynnka.github.io/octomate/en/usage/channels/lark/), [Discord](https://kalynnka.github.io/octomate/en/usage/channels/discord/), [NapCat](https://kalynnka.github.io/octomate/en/usage/channels/napcat/) |
| **Habitats** | `native`, `SRT` (Seatbelt / bubblewrap), `SBX` (microVM sandboxes) — see [Habitats & Volumes](https://kalynnka.github.io/octomate/en/concepts/architecture/habitats-and-volumes/) |
| **MCP Proxy** | [Built-in presets](https://kalynnka.github.io/octomate/en/usage/mcp/presets/) (GitHub, Slack), `bare`, `oauth`, and `oauth_discovery` remote servers |

## Extend & contribute

Contributions, integrations, and ideas are always welcome — whether you'd like to wire in another agent runtime, bring your favorite chat app, build a custom UI client, or add a new MCP connector or Habitat provider.

- Start with the **[Tentacle Principles](https://kalynnka.github.io/octomate/en/concepts/protocols/principles/)** and architecture overview in **[Concepts](https://kalynnka.github.io/octomate/en/concepts/)** to get a feel for how the pieces fit together.
- Pick a walkthrough under **[Extend](https://kalynnka.github.io/octomate/en/extend/)**:
  [Agent Tentacle](https://kalynnka.github.io/octomate/en/extend/guides/agent-tentacle/) ·
  [Channel Tentacle](https://kalynnka.github.io/octomate/en/extend/guides/channel-tentacle/) ·
  [UI / Client](https://kalynnka.github.io/octomate/en/extend/guides/ui-client/) ·
  [MCP Connector](https://kalynnka.github.io/octomate/en/extend/guides/mcp-tentacle/) ·
  [Habitat Provider](https://kalynnka.github.io/octomate/en/extend/guides/habitat/).
- Ready to hack on the codebase? Follow **[Development Setup](https://kalynnka.github.io/octomate/en/extend/contributing/setup/)** and keep the **[API Reference](https://kalynnka.github.io/octomate/en/api/)** handy.

## License

Copyright © 2026 Kalynnka. Licensed under the [GNU Affero General Public License v3.0](LICENSE).
