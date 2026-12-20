---
title: Projects & Workspaces
description: Manage user-owned persistent Project Volumes, optional Git Worktrees, Habitats (native / SRT / SBX), Trunkline file & diff review, REH, and Habitat SSH.
---

Every server-driven task runs inside a user-scoped **Habitat** over a composed **Workspace** — **persistent `Project Volume`s and a confined `Sandbox` for agents, paired with `Trunkline` file browsing, `REH`, and `Habitat SSH` for humans**.

## 1. Create, attach, or promote a `Project`

Projects are **user-owned persistent `Volume`s** (`.octomate/volumes/<owner_id>/projects/<project_id>`). You own the directory directly and can initialize, clone, branch, commit, or keep non-Git working documents inside it however you like.

- **In `Trunkline`:** open **Settings → Projects** to create, rename, or inspect your projects, then select a primary project (and optional **additional projects**) in the new-thread composer before sending the first prompt.
- **From an agent (`Octomate MCP`):** ask your agent to list, create, or update projects (`projects_list`, `projects_get`, `projects_create`, `projects_update`).
- **Promote an ad-hoc chat workspace in place:** a thread started without a project gets a temporary `tree` volume (`volumes/<owner_id>/tree/<volume_id>`). When exploratory work becomes long-lived, call `projects_promote` (or promote from `Trunkline`) to convert that exact directory into a named persistent `Project` without copying or moving files:

> Promote this workspace into a persistent project named `q4-research`.

- **Attach mid-conversation:** if a thread has no project yet, ask the agent to bind a project via [Gateway Teleport](/en/usage/workflows/gateway/#teleport) before file work begins.

:::note[Thread binding rules]
A `Thread` binds to at most one primary `Project` (plus optional `additional_projects`), and only work threads (`thread` / `native_thread`) bind projects — top-level DMs and group rooms stay unbound. Start a new thread when switching to a different primary project.
:::

## 2. Direct Volume vs optional `Worktree` mode

| Mode | When to use | How files behave |
|---|---|---|
| **Direct Volume** *(default)* | Single thread per project, documentation, data analysis, or continuous long-lived repos | The thread operates straight inside the persistent `Project` directory. Files, tool caches, and Git state persist immediately across turns and restarts. |
| **Git `Worktree` mode** *(optional)* | Multiple concurrent threads editing branches of the same Git repository simultaneously | Octomate creates or reuses a detached Git `Worktree` under `.worktrees/<thread_id>` inside the project volume. Requires **Git 2.48+** so relative worktree links remain valid across habitat mount paths. |

## 3. Choose a `Habitat` (`native`, `SRT`, `SBX`)

Each `Agent Tentacle` selects a named habitat (`habitat: <name>`) from `config/octomate.yaml`:

| Habitat | Isolation boundary | Best for |
|---|---|---|
| `native` | Host workspace + each harness's native sandbox | Minimal setup on a trusted personal machine |
| `srt` | OS sandbox via `@anthropic-ai/sandbox-runtime` + isolated `profiles/srt/` (qualified on macOS) | Out-of-the-box local and bare-metal servers without VMs |
| `sbx` | One persistent microVM per user (`@sha256` image) + proxy-managed credentials (never mounts other `profiles/`) | Strictest secret isolation and containerized deployments |

Shared owner volumes mount automatically alongside your project volumes:

- `environments/` — reusable toolchains, virtualenvs, and dependency caches shared across projects
- `attachments/` — uploaded chat files and media exposed read/write to the run
- `profiles/<provider>/` — per-provider credential homes isolated with `protected_paths`

## 4. Inspect files, review diffs, or launch a Sandbox IDE

You never need to SSH blindly or pull branches just to see what an agent changed on your server:

- **Remote file explorer & workspace text search (`Trunkline` / `REH`):** open the workbench pane beside any thread to browse the live `Habitat` directory tree, preview files with syntax highlighting, and search text across the workspace to jump straight to matching lines with zero SSH setup.
- **Git diff review & inline comments (`Trunkline`):** review unstaged changes and agent edits side by side, attach inline review comments to specific lines, and send those comments straight back into the thread composer (even mid-turn via **Steer**).
- **One-click Sandbox IDE (`Habitat SSH` + VS Code `Remote-SSH`):** whenever you want a full editor and debugger inside the exact isolated `Habitat` (`native`, `SRT`, or `SBX` microVM) your agent uses, click **VS Code** in `Trunkline` — zero SSH ports exposed on the server. One-time workstation setup takes two steps:
  1. Install VS Code's **Remote - SSH** extension and set `"remote.SSH.remoteServerListenOnSocket": true` in User Settings (required because Habitats listen on a Unix socket).
  2. Run `octomate login --ssh` once (or print a single thread's config with `octomate habitat ssh-config <thread_id>`) to connect VS Code or your terminal over OAuth WebSocket (`/api/threads/{thread}/workspace/ssh`). See [Trunkline → Sandbox IDE](/en/usage/channels/trunkline/#sandbox-ide-one-click-vs-code-into-the-isolated-habitat).

## 5. Finish and release a workspace

When a task using a worktree or temporary workspace is completely reviewed and delivered, ask the agent to **Dismiss** (`gateway_dismiss`) the workspace. Dismissing saves final state and releases the workspace while keeping the full conversation history intact. Avoid dismissing during ordinary pauses — leave the workspace attached until the work is truly done.

For storage layouts, credential isolation, and `REH` internals, see [Habitats & Volumes](/en/concepts/architecture/habitats-and-volumes/).
