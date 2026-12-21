---
title: Development Setup
description: Local checkout setup for running the Octomate server, Trunkline frontend, Astro Starlight docs, and VS Code debug attachment tasks.
---

This page gets a local Octomate checkout running for Python backend work, `Trunkline` frontend development, and documentation previews.

## 1. Python backend (`octomate`, `cli`, `protocol`)

From the repository root:

```sh
git clone https://github.com/kalynnka/octomate.git
cd octomate
uv sync --all-extras
uv run alembic upgrade head          # creates a dev database under .octomate/
uv run octomate service serve --reload
```

- `uv sync --all-extras` installs the runtime, optional tentacle extras (`codex`, `claude`, `inkling`, `lark`, `discord`, `slack`), development, and docs groups into `.venv/`. Omit `--all-extras` (or pass specific `--extra <name>` flags) for a slimmer environment.
- The local development database lives at `.octomate/octomate.db` inside the checkout. The pytest suite always runs against an in-memory SQLite database and never touches `.octomate/octomate.db`.

## 2. `Trunkline` web workbench

`Trunkline` is a standalone React 19 + Vite workspace under `trunkline/`:

```sh
pnpm --dir trunkline install
pnpm --dir trunkline dev
```

Vite proxies `/api` and WebSocket requests to the local Octomate server automatically.

## 3. Documentation site (Astro Starlight)

The bilingual docs site lives under `docs/` and shares Lonetrail design tokens and fonts directly from `trunkline/`:

```sh
pnpm --dir docs install
pnpm --dir docs dev
```

Open `http://127.0.0.1:4321/` (redirects to `/en/`). In VS Code, you can also run the **`Docs (reload)`** launch configuration from the Run and Debug panel.

To regenerate static API reference pages after editing Python docstrings or signatures:

```sh
uv run --no-sync python docs/scripts/generate_api.py
```

## 4. Debug native CLI attachments

In this checkout, the VS Code tasks **Octomate: debug attachment on** and **Octomate: debug attachment off** toggle native `Codex` and `Claude Code` hooks and user-level MCP entries together between the local dev server and your standalone installed CLI:

- The **off** task uses the standalone `octomate` CLI (upgrade it independently with `octomate upgrade`).
- Restart the agent runtime after toggling so it reloads the updated MCP entry.
- A `Claude Code` MCP entry installed with `local` or `project` scope overrides the user-level entry; remove it with `octomate claude mcp uninstall` using that scope from the project directory if you want it to follow the debug switch.
