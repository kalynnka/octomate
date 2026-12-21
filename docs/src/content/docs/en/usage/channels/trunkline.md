---
title: Trunkline
description: Octomate's agent-first web workbench — paginated threads, timeline search, workspace explorer & text search, Git diff & inline review comments, Projects, Skills, Artifacts, Habitat SSH, and settings.
---

`Trunkline` is Octomate's built-in **agent-first web workbench**. Start and continue private threads, follow live runs across *every* linked channel and local native session, browse remote `Habitat` files and search text without SSH, review Git diffs with inline comments, manage `Projects`, `Skill Packs`, and `MCP` connectors, and launch a one-click **Sandbox IDE** straight into the isolated `Habitat` whenever you want to edit deeply.

## Configuration

The console API (`type: fastapi`) and static SPA serving (`type: web`) are separate tentacles:

```yaml
tentacles:
  fastapi:
    type: fastapi
    agents: [claude, inkling]
  my_ui:                 # omit in Docker or API-only mode
    type: web
    static_dir: /srv/my-ui/dist
```

The name `my_ui` is yours to choose. Set `static_dir` to the directory containing `index.html` for the Octomate app or your own frontend. Enable one web frontend per server. It serves the app at `/`.

- Requires an `auth:` block in `config/auth.yaml`. Browser requests authenticate via `HttpOnly` session cookies and require `X-Octomate-Request: 1` on writes (same origin).
- Keep the `type: fastapi` YAML key stable (e.g. `trunkline` if upgrading an existing installation, or `fastapi` on a new one): threads and profiles store that key as `channel_tentacle_id`.
- Build locally with `pnpm --dir app install --frozen-lockfile && pnpm --dir app build` (or run `pnpm --dir app dev` on `http://localhost:5173`, proxying `/api` and `/oauth` to `127.0.0.1:8000`).

### Native companion app OAuth sign-in

Native companion clients and `octomate login --ssh` authenticate through Trunkline's browser consent page without copying passwords or API keys by setting `auth.oauth_issuer_url` (and `auth.oauth_ui_url` if served on a distinct frontend origin) in `config/auth.yaml`:

```yaml
auth:
  oauth_issuer_url: https://octomate.example.com
```

`api:read` grants live observation without mutating state; `api:write` grants turns, interruptions, operations, and approvals. See [API Reference → Accounts & OAuth](/en/api/config/auth/).

## Workbench capabilities

### Threads, live timeline, and composer

- **Paginated thread sidebar & quick dial:** browse threads across `Trunkline`, `Slack`, `Lark`, `Discord`, `NapCat`, and synced local native sessions in the redesigned sidebar, updating live over WebSocket (`/api/trunkline/live/user` & `/api/trunkline/live/activity`), with quick-dial agent runs from the sidebar.
- **Incremental history & timeline search:** long threads load history incrementally as you scroll, and built-in timeline search (`POST /api/trunkline/threads/{thread_id}/messages/search`) jumps straight to matching messages anywhere in the thread.
- **Async execution & live sync:** tasks keep running asynchronously on your server even if you switch away or close the tab; opening a thread subscribes to `/api/trunkline/live?thread_id=...&replay=batch` before reading the durable ledger so you pick up right where it stands without missing progress.
- **Mid-turn follow-ups & Steering:** Steering works across every Octomate channel; in `Trunkline`, once a turn is active and the harness is ready, the composer surfaces dedicated **Stop (`■`)** and **Steer (`↵`)** controls (**Settings → Preferences → Composer**). Press `Enter` (or `⌘↵` / `Ctrl+↵` in the expanded composer) to send follow-up text, attachments, or inline diff review comments immediately (see [Threads & Chat Rooms](/en/usage/workflows/threads/#mid-turn-follow-ups-and-steering) for per-runtime behavior).
- **Model, effort, permissions & attachments:** pick agent, model, primary/additional `Projects`, optional `Worktree` mode, and reasoning effort on the first turn; switch effort (`/effort [level]`) and permission modes live; upload and preview images, videos, and PDFs with persisted thumbnails.
- **Slash command finder (`/`):** groups **Gateway** commands (`/summon`, `/teleport`, `/effort`, `/new`) and the active agent's native commands/skills, showing inline reasons for disabled items.

### Teleport and Summon

- Trigger **Teleport** or **Summon** from the header split button or `/` composer.
- **Teleport** browses connected destinations level by level (`Trunkline`, `Slack`, `Lark`, `Discord` servers/channels) and forks a private conversation — including native `Claude Code` or `Codex` sessions — into an independent server thread with its history, model, effort, permissions, and project binding.
- **Summon** hands off the current thread to another available agent with your brief.

### Workspace explorer, text search & diff review (`REH`)

- **Workspace explorer & previews:** browse remote `Habitat` directories across threads, read and preview files directly in `Trunkline` over `REH` with zero SSH setup.
- **Workspace text search:** search text across a thread's workspace and jump straight to the matching file and line.
- **Git diff review, recorded edits & inline review comments:** inspect Git changes alongside recorded agent edits, leave inline review comments that flow straight back into the conversation, and manage Git changes directly from the workbench.

### Sandbox IDE (One-Click VS Code into the isolated `Habitat`)

`Trunkline` stays agent-first instead of rebuilding a heavy IDE in the browser. Whenever you want your full desktop editor, keybindings, debugger, and extensions, click **VS Code** in the thread header to open a **Sandbox IDE** attached straight inside the exact isolated `Habitat` (`native`, `SRT`, or `SBX` microVM) your agent is working in:

- **Zero exposed SSH ports:** connects over an OAuth-authenticated WebSocket SSH tunnel (`/api/threads/{thread}/workspace/ssh`, with `agent_forwarding` disabled) directly into the sandbox — you and your agent share the exact same live `Project Volume` and runtime environment.
- **Local native sessions too:** on a synced local native thread, the same **VS Code** button opens your local folder directly and reopens its Claude Code / Codex extension session.
- **One-time workstation setup for Remote-SSH:**
  1. Install VS Code's **Remote - SSH** extension and enable Unix socket listening in VS Code User Settings (**required** for Habitats; otherwise VS Code reports `Failed to parse remote port`):
     ```json
     "remote.SSH.remoteServerListenOnSocket": true,
     "remote.SSH.remotePlatform": {
       "macos.*.octomate.invalid": "macOS",
       "linux.*.octomate.invalid": "linux"
     }
     ```
  2. Run `octomate login --ssh --url 'https://octomate.example.com'` once locally to authorize `habitat:ssh` and add the OpenSSH `Include` entry to `~/.ssh/config`.
  3. Click **VS Code → Open in VS Code** in `Trunkline` to drop straight into that thread's Sandbox IDE.

### Artifacts & MCP Apps

- Proxied `MCP Apps`, uploaded `File`/`HTML` artifacts, `Codex` bounded HTML visualizations, and **captured native `Codex` / `Claude Code` apps** render inline as themed cards alongside tool output, with **Fold**, **Open** (standalone viewer), and **Reload** controls.
- Artifacts stay strictly owner-scoped behind authentication. See [Artifacts](/en/usage/workflows/artifacts/).

### Projects, Skills, Habitats, MCP & settings

Trunkline's settings drawer organizes deployment and personal controls into dedicated sections — all effective without restarting the server:

| Section | What you can manage |
|---|---|
| **Dashboard & Agents** | Registered agents, live driving/reading counts, discovered `(model, effort)` routes, and Gateway state |
| **Projects & Habitats** | Create, rename, archive, or promote persistent `Project Volume`s; inspect active `Habitat` states |
| **MCP & Skills** | Install, authorize, pause, reconnect, or remove `MCP` connectors; install and manage `Skill Pack`s |
| **Profile & API Keys** | Linked IM channel profiles, password management, and scoped personal API keys (`hooks`, `mcp`, `acp`) |
| **Preferences (`Appearance` & `Composer`)** | Local browser theme & typography preferences, and default in-turn follow-up action (`Steer`) |
