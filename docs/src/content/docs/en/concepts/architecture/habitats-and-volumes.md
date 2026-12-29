---
title: Habitats & Volumes
description: How Octomate isolates agent execution with Habitats (native, SRT, SBX), composes persistent user Volumes and optional Git Worktrees, exposes REH RPC and Sandbox IDE (Habitat SSH), and documents the verified sandbox & credential isolation matrix.
---

Octomate separates **where an agent executes** (`Habitat`), **where files and credentials persist** (`Volume` & `Profile`), and **how humans inspect or edit the same remote workspace** (`REH`, `Trunkline`, and **Sandbox IDE / `Habitat SSH`**).

## Persistent Volumes & composed Workspaces

Projects are **user-owned persistent `Volume`s** managed in SQLite (`volumes` and `projects` tables):

1. **Owner-scoped storage root (`.octomate/volumes/<owner_id>/`):**
   - `projects/<project_id>` — named persistent `Project` volumes created via `Trunkline` or `Octomate MCP` (`projects_create`). Git initialization, remotes, branches, and commits belong directly to the user and agent inside the habitat.
   - `tree/<volume_id>` — temporary working volumes created for projectless chats (`ephemeral=True`). Any active chat tree can be promoted in place (`projects_promote`) into a named persistent `Project` without moving files.
   - `environments/` — reusable dependency caches and environments persisted across runs.
   - `attachments/` — uploaded chat media and files made available to agent turns.
   - `tmp/` — thread-scoped temporary directories (`TMPDIR`) isolated per thread under `<thread_id>/`.
   - `profiles/<provider>` — per-habitat credential home (`native`, `srt`, `sbx`), carrying persisted `protected_paths` (such as `.claude/.credentials.json`) enforced even after a tentacle is removed from config.
2. **Composed `Workspace` (`WorkspaceManager.acquire`):** each invocation resolves the thread's primary `Project` volume (or temporary `tree`), any attached `additional_projects`, plus the owner's `environments`, `attachments`, `tmp`, and habitat-matched `Profile` volume, and pairs them with a prepared `Habitat` into a `Workspace`.
3. **Optional detached Git `Worktree` mode (`worktree=True`):** by default, threads work directly inside the persistent `Project` volume. When isolating concurrent threads in a Git project, enabling `Worktree` mode creates or reuses a detached Git worktree under `.worktrees/<thread_id>` inside the project volume (requiring **Git 2.48+** so relative worktree links survive habitat mount root changes).
4. **Unregistered chats:** fall back to a temporary OS directory (`octomate-unregistered/<thread_id>`) and cannot bind persistent projects.

## Habitat providers, `REH` RPC & Sandbox IDE

A `Habitat` (`octomate/habitat/base.py`) wraps runtime startup, concurrent volume mounting (`Mounts`: `home`, `environments`, `attachments`, `tmp`, `working`), an internal **VSCodium `REH` (`1.143.17232+`) RPC bridge** (`octomate/habitat/reh/`), and **Habitat SSH** (`octomate/habitat/ssh.py`).

- **`REH` RPC (`ManagedHabitat`):** powers `Trunkline`'s remote file browser, workspace text search, Git diff review, and managed command execution (`RemoteCommands` + `resident` stdio pipes).
- **Sandbox IDE (`Habitat SSH`):** `octomate login --ssh` registers an OpenSSH `Include` entry using `ProxyCommand octomate habitat ssh-proxy` over an OAuth-authenticated WebSocket (`/api/threads/{thread}/workspace/ssh`), running an in-habitat `AsyncSSH` server (`agent_forwarding=False`, zero exposed SSH ports on the server) for terminal and one-click VS Code `Remote-SSH` access straight inside the sandbox.
- **Single `HabitatManager` & named `HabitatPool`s:** `habitats:` in `config/octomate.yaml` declares named `HabitatPool` instances under one `HabitatManager`; agents referencing the same pool name share one runtime residence per user and release idle runtimes after `idle_timeout` while keeping persistent volumes intact.

### `native` Habitat & intended audience

`native` (`NativeHabitat`) is the zero-dependency default provider: agent processes execute directly on the Octomate server host under the service OS account. Octomate adds **no extra container, microVM, or OS sandbox layer** — confinement relies strictly on each agent harness's own built-in system sandbox (such as Claude Code's native sandbox, Codex `workspace_write`, or DeepSeek `workspace-write`).

:::danger[`native` Habitat exposure risk — personal or trusted small groups only]
Use `native` **only for personal deployments or small, mutually trusted groups**:
- Every user's agent runs directly on the server host under the same OS service account; Octomate separates directories at the application layer without a hard OS or VM tenant boundary.
- Switching a conversation to a permissive mode (`full_access`, `danger-full-access`, `bypassPermissions`) or approving an arbitrary shell command allows the agent process to reach host files, local networks, and sibling data accessible to that OS service account.
- For multi-user deployments, untrusted prompts, or strict credential isolation, use **`SRT`** or **`SBX`** instead.
:::

:::note[Habitat path independence]
Treat every `Volume` as storage mounted inside the `Habitat`, never assumed to sit directly on core's local filesystem. Core delivers transcripts and files by content or authorized storage reference and resolves destination paths inside the target `Habitat`.
:::

## Sandbox isolation & verification matrix

### 1. Habitat provider support & boundary comparison

| Dimension | `native` | `SRT` (`workspace`) | `SBX` (`hosted`) |
|---|---|---|---|
| **Recommended use** | Personal / trusted small groups only | macOS local & bare-metal servers | Multi-user, containerized deployments, strict secret isolation |
| **Qualified host OS** | macOS · Linux | **macOS only** (Linux & Windows unverified) | **macOS 14+ (Apple Silicon)** · **Ubuntu 24.04+ (amd64/arm64 + KVM)** |
| **Process & FS confinement** | Harness's own built-in system sandbox only (host process) | `@anthropic-ai/sandbox-runtime` (macOS Seatbelt) + `protected_paths` | One persistent microVM per user (`@sha256` immutable image) |
| **Egress network rules** | None (inherits host network) | Domain denylist (`denied_domains`) | Controlled via host proxy, separated from host credentials |
| **Cross-invocation / cross-habitat secret isolation** | Directory separation only; same OS user has no hard boundary | `profiles/srt/` + `protected_paths` isolate other invocations and `SBX` | **Strongest:** host proxy credential vault; never mounts `profiles/native/` or `profiles/srt/` |
| **Agent's own shell reading secrets** | **High** (anything readable by the service OS account) | Present for `Claude Code` inside SRT (see warning below) | **Zero exposure** (guest holds placeholders only; `ssh.agentForwardingEnabled=false` enforced) |
| **Sandbox IDE (`Habitat SSH`)** | Supported (attaches to host workspace) | Supported (Unix socket + `AsyncSSH`, `agent_forwarding=False`) | Supported (attaches straight inside microVM `AsyncSSH`, `agent_forwarding=False`) |

### 2. Agent × Habitat execution & test coverage matrix

| Agent | `native` | `SRT` (macOS) | `SBX` (microVM) | Verified boundaries & notes |
|---|---|---|---|---|
| **`Claude Code`** | Host (Claude native sandbox) | Harness + tools run inside SRT | Full harness inside microVM (proxy credentials) | Verified cross-invocation denial, native `Read`/`Edit` deny rules, `SBX` physical exclusion, and bidirectional session forks; self-Bash inside SRT and real macOS Keychain subscription refresh remain caveats (see below) |
| **`Codex`** | Host (Codex `workspace_write`) | Managed client + SRT workspace | Runs inside microVM (proxy credentials) | Verified per-habitat client pooling, permission enforcement, read-only fallback when `os_sandbox` is absent, and stream cancellation |
| **`DeepSeek Harness`** | Host (`workspace-write`) | Private home listener + SRT workspace | Runs inside microVM | Verified private home isolation, child reaping, and per-habitat pooling |
| **`Inkling`** | Host process + workspace tools | Driven in core; tools run in SRT | Driven in core; tools run in microVM | Auth & inference stay in core; verified tool execution, timeout reaping, concurrent I/O, and symlink/path escape refusal |
| **`ACP` (`acp_agent`)** | Host (relies on external provider sandbox) | **Partial:** provider stays on host; only client-delegated FS/terminal calls enter SRT | Runs inside microVM | Verified workspace/symlink guards and terminal reaping; `SRT` cannot prove an external provider never bypasses delegation |

## Credential isolation: `profiles/<provider>/`

Owner storage separates each habitat provider's home directory under `profiles/`:

```text
.octomate/volumes/<owner_id>/
├── profiles/
│   ├── native/               # Home volume for native habitats
│   ├── srt/                  # Home volume for SRT habitats (with protected_paths)
│   └── sbx/                  # Home volume for SBX guests (proxy placeholders only)
├── projects/<project_id>/    # Named persistent Project volumes (optional .worktrees/<thread_id>)
├── tree/<volume_id>/         # Ephemeral chat volumes (promotable to Projects)
├── environments/             # Reusable dependency environments & caches
├── attachments/              # Uploaded chat attachments
└── tmp/                      # Thread-scoped temporary directories (TMPDIR)
```

:::caution[Known SRT boundaries & exposure risks]
1. **`Claude Code` shell boundary inside `SRT`:** `Habitat.mount_key`, `profiles/srt/`, persisted `protected_paths`, and native `Read`/`Edit` deny rules are verified to block *other* SRT invocations and `SBX` from reading credentials. However, because Claude Code's harness and its shell subprocesses currently share one non-nestable SRT boundary, an approved arbitrary Bash command inside Claude's own SRT run can still access its own profile (and real macOS Keychain subscription refresh across SRT runs as well as Windows runtimes remain unverified). Use **`SBX`** whenever you require strict zero-exposure secret isolation.
2. **`ACP` partial confinement under `SRT`:** External ACP provider binaries run on the host and only delegated filesystem/terminal operations enter SRT; ACP cannot verify that a provider never uses built-in host tools.
3. **Shared owner volumes:** Anything stored under `projects/` or `environments/` is visible to every habitat belonging to that owner. Keep real provider credentials on host-authenticated runtimes, inside isolated `profiles/<provider>/`, or inside `SBX`'s host proxy vault.
:::

See [API Reference → Habitats & Volumes](/en/api/habitats/) and [Build a Habitat Provider](/en/extend/guides/habitat/).
