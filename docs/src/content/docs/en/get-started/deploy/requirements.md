---
title: Requirements
description: Host prerequisites for installing and operating Octomate on macOS, Linux, or Docker Compose.
---

For your first deployment, start with one agent (`Claude Code` or `Codex`) and `Trunkline`. External chat channels, OAuth apps, and remote networking can be added once your first conversation works.

:::tip[Using Octomate Desktop on Apple Silicon macOS?]
The [Desktop App (macOS)](/en/get-started/deploy/desktop/) bundles its own `Python 3.14` runtime and prebuilt `Trunkline` — you do **not** need to install `uv`, `Python`, or `pnpm` locally (unless you later add `SRT` or Node-based runtimes). Sorry — Desktop is Apple Silicon macOS only for now; Linux, Windows, and Intel Mac users should follow the server prerequisites below.
:::

:::caution[One server instance per database]
Octomate currently runs as one server instance per database (`replicas: 1`). See [Deployment Tiers](/en/get-started/deployment-tiers/) for the architectural roadmap.
:::

## Prerequisites

| Requirement | Where it is needed | Why |
|---|---|---|
| [uv](https://docs.astral.sh/uv/getting-started/installation/) | Native server, macOS/Linux wizard host, and native client machines | Installs `octomate-cli` and locked Python dependencies |
| `Git` (2.48+ for optional Worktrees) | Native server or Docker build host | Checks out release tags and powers optional detached Git `Worktree`s inside `Project Volume`s (relative worktree links) |
| `Python 3.12+` | Native server (bundled in Docker) | Minimum runtime; manual setup selects Python 3.13 via `uv` |
| Your agent CLI and login | Each machine where that agent runs | Native sessions use the client machine's login; server-driven runs use the server account's login |
| `Node.js 22.12+` (24 recommended) and `pnpm` | Native host building `Trunkline` or running `SRT` / `dsh` / `codex-acp` (bundled in Docker) | Builds the web console and runs Node-based sandboxes and agent runtimes; a headless Python server can run without `pnpm` |
| `Docker` & `Compose 2.24.0+` | Docker build and runtime host | Builds the images and manages persistent bind mounts |
| `VSCodium REH` (`1.143.17232+`) *(optional)* | Server host running `native` / `SRT` `ManagedHabitat`s | Powers `Trunkline`'s remote file browser, workspace search, Git diff review, and IDE `REH` bridge |
| `SRT` (`@anthropic-ai/sandbox-runtime`) *(optional)* | macOS host using `type: srt` | OS-level Seatbelt sandboxing verified with `octomate habitat setup srt --check` |
| `Docker SBX` (`0.51.0`) *(optional)* | Host using `type: sbx` | Persistent per-user microVM sandboxes verified with `octomate habitat setup sbx` (`ssh.agentForwardingEnabled=false`) |
| `Tailscale Serve` or `Caddy` / `Nginx` *(optional)* | Remote access & OAuth | Terminates private HTTPS for `Trunkline`, `octomate login`, MCP OAuth, and `Habitat SSH` WebSockets |

## Authentication & package boundaries

- **Log in as the service account, never with `sudo`.** An agent login on your laptop does not authenticate a server on another host. Docker deployments log in inside the container using its [persistent agent home](/en/get-started/deploy/docker/#3-authenticate-the-agents).
- **Keep `octomate-cli` installed as a standalone `uv` tool.** The repository releases five components independently: `octomate` (server, includes CLI), `octomate-cli` (client/operator CLI), `octomate-protocol` (shared wire contract), `octomate-web` (prebuilt `Trunkline` web bundle), and `octomate-app` (Apple Silicon macOS Desktop `.dmg`). Managed macOS server upgrades refuse to run from the service's own `.venv`.

## Choose your deployment path

- [Desktop App (macOS)](/en/get-started/deploy/desktop/) — first-class Tier 1 local app with bundled Python and `Trunkline` (sorry — Apple Silicon macOS only for now).
- [macOS Server](/en/get-started/deploy/macos/) — end-to-end tested `LaunchAgent` server flow.
- [Linux](/en/get-started/deploy/linux/) — `systemd --user` service under your service account.
- [Docker](/en/get-started/deploy/docker/) — containerized Compose setup (recommended path for **Windows** via Docker Desktop Linux containers; no host Python or `uv` needed for server preparation).
- [Manual Setup](/en/get-started/deploy/manual/) — source checkout and foreground execution for custom supervisors.
