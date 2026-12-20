---
title: Core Concepts
description: A three-minute mental model of Octomate — Tentacles, Chats & Group Chats vs Threads, Habitats & Volumes, Projects, Gateway, and Trunkline — before you install or configure anything.
---

Octomate introduces a small set of domain terms used across configuration, `Trunkline`, and every usage guide. Reading this page once before deploying or using Octomate gives you the complete mental model.

:::tip[Hover any highlighted term]
Throughout the guide pages, domain terms carry a subtle dotted underline. Hover or focus any of them to see its quick definition and jump straight to its detailed documentation.
:::

```mermaid
flowchart LR
    Surfaces["Channel Tentacles<br/>Trunkline · Slack · Lark · Discord · NapCat"] <--> Core["Octomate Server<br/>Threads · History · Gateway · MCP Proxy"]
    Core <--> Agents["Agent Tentacles<br/>Claude Code · Codex · DeepSeek · ACP · Inkling"]
    Agents <--> Habitat["Habitat (native / SRT / SBX)<br/>Project Volumes · Profiles · REH · SSH"]
    Core <--> MCP["MCP Tentacles<br/>GitHub · Linear · Custom MCP"]
```

## Tentacle

In Octomate, every integration managed by the server is a **Tentacle**, configured under `tentacles:` in `tentacles.yaml`. There are three kinds:

| Kind | What it connects | Examples |
|---|---|---|
| **Agent Tentacle** | An AI agent runtime that executes turns, streams progress, raises approvals, and optionally ingests local CLI sessions | `Claude Code`, `Codex`, `DeepSeek Harness`, `ACP`, built-in `Inkling` |
| **Channel Tentacle** | A surface where people talk to agents and view output | `Trunkline` (web workbench), `Slack`, `Lark / Feishu`, `Discord`, `NapCat` |
| **MCP Tentacle** | An upstream remote MCP tool server template users can install and authorize once | Built-in `GitHub` / `Slack` presets, `bare`, `oauth`, `oauth_discovery` |

Every `Channel Tentacle` binds one or more `Agent Tentacle` IDs (`agents: [...]`). The first bound agent handles new requests by default, while every model of every bound agent is reachable from that channel.

## Native vs Driven

Throughout Octomate, **`Native`** and **`Driven`** distinguish **who launches and controls the agent**:

| Aspect | `Native` (local client session) | `Driven` (server-driven session) |
|---|---|---|
| **Who drives it** | You launch and control the agent directly in your own CLI, app, or IDE (`Claude Code`, `Codex`, `DeepSeek`) | Octomate Server launches and drives the agent in response to messages from `Trunkline` or a chat channel |
| **Host & files** | Runs on your local machine over local files, keeping all local plugins and settings | Runs on your server inside an isolated `Habitat` and managed `Workspace` / `Project Volume` |
| **Octomate's role** | **Read-only live observation** via Hooks + `Tailer` into `Trunkline` and `History` without taking over your local process; with `Octomate MCP` connected, the agent can call `Gateway`, `History`, and `MCP Proxy` | Full lifecycle control: live streaming, interactive approval/question cards in `Trunkline` & IM, mid-turn `Steer`, interruption, and handoffs |
| **Moving between them** | **`Teleport`** forks an active `Claude Code` or `Codex` session (history, model, permissions) into an independent `Driven` thread on your server | Resuming a driven session locally deduplicates already-recorded driven turns by runtime turn ID and ingests only new local turns |

:::note[`Native` session vs `native` Habitat provider]
For sessions, **`Native`** means an agent running directly in your local client. Under server `habitats:` configuration, lowercase **`native`** names the Habitat provider that runs directly on the server host (without `SRT` or `SBX`) — which still executes server-**`Driven`** turns.
:::

## Chat, DM, Group Chat, Thread & Conversation

Octomate separates **where people talk** from **isolated units of work**:

- **DM (Direct Message):** a private 1:1 chat with the bot. By default (`dm_strategy: continuous` on `Lark`, `Discord`, `NapCat`, and `Trunkline`), messages stay in one continuous session so you can chat naturally without spawning a new thread on every message. `Slack` uses `dm_strategy: thread` to open a sub-thread per top-level DM.
- **Group Chat:** a shared multi-person room (`Slack` channel, `Lark` group, `Discord` text channel, `NapCat` group). Mentioning the bot starts an **isolated task Thread** seeded with a bounded recap of recent room messages (`recap`), so unrelated topics never bleed into each other. Quoting or replying to an earlier task message continues or forks that specific task.
- **Thread:** the durable unit of work and chat ledger in Octomate. A `Thread` belongs to a registered owner, binds at most one primary `Project` (plus optional additional projects), and stays searchable in `History`.
- **Conversation:** one `Agent Tentacle`'s model history and external runtime session (`external_id`, permission mode, effort level) inside a `Thread`. Handing a thread from `Claude Code` to `Codex` creates a second `Conversation` inside the same `Thread`.

## Habitat, Volume, Profile, REH & SSH

When Octomate runs an agent on your server, it executes inside a **Habitat** rather than loose host directories:

- **Habitat:** a user-scoped execution environment providing persistent storage + sandbox confinement for the agent, and remote file/IDE access for humans. Named habitats live under `habitats:` in `octomate.yaml`:
  - **`native`** — runs harnesses directly on the server host inside each harness's own sandbox.
  - **`srt`** — confines workspace execution with Anthropic's `@anthropic-ai/sandbox-runtime` (macOS Seatbelt / domain deny rules; currently qualified on macOS).
  - **`sbx`** — runs one persistent microVM per registered user from an immutable `@sha256` image with proxy-managed credentials.
- **Volume:** a persistent, owner-scoped directory under `.octomate/volumes/<owner_id>/` mounted into the habitat — `projects/<id>` (named projects), `tree/<id>` (temporary chat workspaces), `environments/` (reusable dependency caches), `attachments/`, and `profiles/<provider>/`.
- **Profile:** a per-habitat home directory (`volumes/<owner_id>/profiles/<provider>`) that keeps harness credentials physically separated between `native`, `SRT`, and `SBX` and enforces `protected_paths`.
- **REH (Remote Extension Host):** VSCodium's remote host (`1.143.17232+`) running inside the `Habitat`. It powers `Trunkline`'s remote file browser, workspace text search, Git diff review, and managed command execution.
- **Habitat SSH & Sandbox IDE:** OAuth-authenticated OpenSSH over WebSocket (`octomate login --ssh`, `/api/threads/{thread}/workspace/ssh`) — zero exposed SSH ports on the server, powering `Trunkline`'s one-click **Sandbox IDE** (VS Code `Remote-SSH`) straight inside any thread's isolated `Habitat` (`native`, `SRT`, or `SBX` microVM) so you and your agent share the exact same live environment.

## Project & Workspace

- **Project:** a user-owned, named persistent `Volume` managed in `Trunkline` or via MCP (`projects_create` / `projects_promote`). A project is a persistent directory whose Git remotes, branches, and files you and your agent control directly inside the habitat.
- **Workspace:** the composed set of volumes mounted for a turn (primary `Project` or temporary chat tree, optional `additional_projects`, `environments`, `attachments`, and owner `Profile`).
- **Worktree (optional):** when working on concurrent threads in the same Git project, a thread can enable **Worktree mode** to create a detached Git worktree under `.worktrees/<thread_id>` inside the project volume (requires Git 2.48+).
- **Promote:** any projectless chat starts in a temporary `tree` volume that can be promoted in place (`projects_promote`) to a named persistent `Project` without moving its files.

## Gateway

**Gateway** moves work across agents, channels, and machines without losing context:

- **`Teleport`** — forks an active local (`Claude Code` / `Codex`) or private session onto your server `Habitat` or another private channel with its history, model, and permission posture intact.
- **`Summon`** — hands off work (or spins up a parallel thread) with another `Agent Tentacle` using a curated brief.
- **`Scheme`** — pulls a shared `Group Chat` topic into a private DM or `Trunkline` thread with a summary brief.
- **`Commission` / `Whisper`** — lets `Inkling` delegate background work non-interactively to another agent and ask follow-ups.

## Artifacts

An **Artifact** is an owner-scoped, persisted deliverable that lives independently of any single thread, managed through `Octomate MCP` and rendered safely behind authentication:

- **`FileArtifact`:** text or binary deliverables uploaded via `artifact_create`, served with authenticated download and preview cards.
- **`HtmlArtifact`:** static HTML reports, diagrams, or `Codex` visualizations rendered inside an isolated browser sandbox origin (`artifacts.sandbox_origin`), viewable inline in `Trunkline` or full-screen.
- **`McpAppArtifact`:** interactive **`MCP Apps`** returned by proxied MCP tools or automatically captured from native `Codex` / `Claude Code` runs, replayed inline inside `Trunkline` and linked from IM channels.

## Trunkline, MCP Proxy & Skill Packs

- **`Trunkline`:** Octomate's agent-first web workbench — unified `Thread` timeline, live streaming, approval cards, workspace file browser & text search, Git diff & inline review comments, project management, and `MCP` / `Skill Pack` / account settings.
- **`MCP Proxy`:** connect upstream MCP services once per user with isolated OAuth tokens, persisted catalogs, ranked tool search, and proxied `MCP Apps` callbacks.
- **`Skill Packs`:** install reusable Agent Skill bundles (`SKILL.md` + resources from GitHub, Vercel `npx skills add`, ZIP, or files) privately per user and expose them to agents through `Octomate MCP`.

Ready to launch? Continue to [Quickstart](/en/get-started/quickstart/) or jump straight into [Usage](/en/usage/).
