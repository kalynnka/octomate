---
title: macOS Server
description: End-to-end tested macOS Tier 2a server deployment using the interactive wizard and a GUI LaunchAgent.
---

:::tip[Looking for the bundled Mac app?]
For personal local use on an Apple Silicon Mac without installing `uv`, `Python`, or `pnpm`, start with **[Desktop App (macOS)](/en/get-started/deploy/desktop/)** (Tier 1). Follow this page when you want an always-on **Tier 2a** `LaunchAgent` server for multi-device access, IM channels, or Intel Macs.
:::

**macOS is Octomate's primary end-to-end tested server deployment flow.** The CLI prepares an isolated installation directory and runs Octomate as a GUI `LaunchAgent` under your desktop account, keeping the server in the same user context as your agent harnesses and their logins.

Prefer to hand installation to your agent? Copy the prompt in [Quickstart](/en/get-started/quickstart/#tldr--let-your-agent-set-up-a-server).

## 1. Prepare with the wizard

Install the [Requirements](/en/get-started/deploy/requirements/) and complete login in your chosen agent once as your desktop user (without `sudo`). Then install the standalone operator CLI and run the wizard:

```sh
uv tool install octomate-cli
octomate --version
octomate service init --prepare
```

Choose a fresh installation directory, port `8000`, the agent you already use, and `Trunkline`. External channels can wait until `Trunkline` works.

Preparation selects the latest stable `octomate-vX.Y.Z` release, clones it into `app/`, installs locked dependencies, and creates:

| Path | Purpose |
|---|---|
| `config/*.yaml` | Server settings and selected tentacles |
| `.env` | Three freshly generated authentication salts |
| `CONFIGURATION.md` | Checklist tailored to your selections |
| `control/io.octomate.server.plist` | Draft GUI `LaunchAgent` definition |
| `logs/prepare.log` | Preparation output and build diagnostics |

Preparation creates no database or account, does not build `Trunkline`, and starts no service. Selected `Slack`, `Lark`, and `Discord` channels start disabled with credential placeholders.

<details>
<summary>Non-interactive flags and local development checkouts</summary>

To prepare the default directory non-interactively with `Claude Code`, `Codex`, and `Trunkline`:

```sh
export OCTOMATE_INSTALL_ROOT="$HOME/Library/Application Support/Octomate"
octomate service init --prepare \
  --root "$OCTOMATE_INSTALL_ROOT" --port 8000 \
  --agent claude --agent codex --channel trunkline --yes
```

`--yes` requires `--root`, `--port`, `--agent`, and `--channel` (pass `--channel none` to omit channels). Optional MCP presets are offered in the interactive wizard.

Pass `--source /path/to/checkout` to copy a local Git working tree (including uncommitted tracked/untracked files, excluding ignored files) for development testing. Development checkouts are not clean release installations for managed upgrades.

</details>

## 2. Review and validate configuration

Export your installation paths in each setup terminal and work from the installation root:

```sh
export OCTOMATE_INSTALL_ROOT="$HOME/Library/Application Support/Octomate"
export OCTOMATE_HOME="$OCTOMATE_INSTALL_ROOT/config"
export OCTOMATE_DB_URL="sqlite+aiosqlite:///$OCTOMATE_INSTALL_ROOT/octomate.db"
cd "$OCTOMATE_INSTALL_ROOT"
```

Work through `CONFIGURATION.md` in order:

1. **Server address (`config/octomate.yaml`)** — keep `host: 127.0.0.1` and port `8000`.
2. **Browser sign-in (`config/auth.yaml`)** — set `auth.cookie_secure: false` for loopback HTTP (the generated default is `true`, which requires HTTPS). Preserve the generated authentication salts.
3. **Agent (`config/tentacles.yaml`)** — keep your chosen agent enabled with its standard approval mode (`default` for `Claude Code`, `user_review` for `Codex`).
4. **Console (`type: fastapi` in `config/tentacles.yaml`)** — keep your agent listed under `agents`. You will add a separate `type: web` block with `static_dir` after building `Trunkline`.
5. **Optional channels** — leave unfinished channels disabled. If you store credentials in `.env`, delete matching YAML placeholders because YAML takes precedence.

:::note[Driven runs and inherited hooks]
Driven runs reuse harness authentication, while Octomate isolates inherited hooks, plugins, and local MCP entries so driven behavior stays reproducible. Configure shared tools via [MCP Proxy](/en/usage/workflows/mcp-proxy/). Your native local sessions keep all their customizations.
:::

Inspect `control/io.octomate.server.plist` as well: it captures `PATH`, `HOME`, config/database paths, and selected harness/proxy/certificate variables from the shell that ran the wizard, because `launchd` does not source your shell profile.

Recheck the completed configuration without modifying files:

```sh
octomate service init --prepare --root "$OCTOMATE_INSTALL_ROOT"
```

Also run the [read-only configuration check](/en/get-started/config/server/#validate-without-starting) to confirm the resolved `OCTOMATE_DB_URL` points to this installation's `octomate.db`.

## 3. Initialize the database

:::caution[This command writes to the selected database]
Confirm the resolved `OCTOMATE_DB_URL` before continuing. For existing data, follow [Upgrades & Backups](/en/get-started/operations/upgrading/).
:::

From the installation root:

```sh
"$OCTOMATE_INSTALL_ROOT/app/.venv/bin/alembic" \
  -c "$OCTOMATE_INSTALL_ROOT/app/octomate/migrations/alembic.ini" upgrade head
"$OCTOMATE_INSTALL_ROOT/app/.venv/bin/alembic" \
  -c "$OCTOMATE_INSTALL_ROOT/app/octomate/migrations/alembic.ini" current
```

## 4. Build Trunkline

```sh
cd "$OCTOMATE_INSTALL_ROOT/app/app"
pnpm install --frozen-lockfile
pnpm build
cd "$OCTOMATE_INSTALL_ROOT"
```

Add a `type: web` block with the absolute `static_dir` path to `config/tentacles.yaml` alongside your `type: fastapi` console channel (YAML does not expand shell variables, and the directory must exist at startup):

```yaml
tentacles:
  claude:
    type: claude
    permission_mode: default
  trunkline:
    type: fastapi
    agents: [claude]
  ui:
    type: web
    static_dir: /Users/alice/Library/Application Support/Octomate/app/app/dist
```

## 5. Run once and create your account

Start the server in the foreground:

```sh
"$OCTOMATE_INSTALL_ROOT/app/.venv/bin/octomate" service serve
```

In a second terminal (with the same exports from step 2), issue a registration link:

```sh
"$OCTOMATE_INSTALL_ROOT/app/.venv/bin/octomate" service invite --url http://127.0.0.1:8000
```

Open the printed link, register, sign in, and reload once to confirm session persistence. Send a test prompt in `Trunkline` to verify your agent's login and driven execution, then run the [anonymous HTTP checks](/en/get-started/deploy/manual/#7-run-and-verify) to confirm protected endpoints return `401`.

## 6. Activate the GUI LaunchAgent

Stop the foreground server (`Ctrl+C`), ensure `~/Library/LaunchAgents/io.octomate.server.plist` does not belong to another installation, then install and start the agent:

```sh
mkdir -p "$HOME/Library/LaunchAgents"
cp -n "$OCTOMATE_INSTALL_ROOT/control/io.octomate.server.plist" \
  "$HOME/Library/LaunchAgents/io.octomate.server.plist"
chmod 600 "$HOME/Library/LaunchAgents/io.octomate.server.plist"
octomate service start
octomate service status
octomate service verify
```

:::note[Desktop login session requirement]
**The desktop macOS user must remain logged in.** Closing SSH does not stop the `LaunchAgent`, but logging out of the macOS desktop session does. After a reboot, sign back in before expecting Octomate to come online, and adjust system sleep settings to match your unattended usage.
:::

## 7. Connect your local agents

Follow [Connect Local Agents](/en/get-started/clients/) on each machine where you run native agents. Verification is complete when a native prompt appears in `Trunkline`, the agent can call `gateway_inspect` over MCP, and everything still works after `octomate service restart`.

## Daily commands

For remote access from other devices, set up [Tailscale Serve](/en/get-started/operations/networking/#tailscale-serve).

| Command | Action |
|---|---|
| `octomate service status` | Show `launchd` loaded/enabled state, PID, revision, and paths |
| `octomate service logs --follow` | Stream service stdout and stderr |
| `octomate service verify` | Verify schema version and protected HTTP routes (no model calls) |
| `octomate service start` | Enable and start the `LaunchAgent` (requires current schema) |
| `octomate service restart` | Restart the current release without migrating data |
| `octomate service stop` | Stop and keep disabled across logins until `start` |
| `octomate service upgrade` | Back up DB, upgrade release, migrate, and restart |
| `octomate upgrade` | Upgrade the standalone `octomate-cli` tool |

Read [Upgrades & Backups](/en/get-started/operations/upgrading/) before upgrading. Always run `octomate service upgrade` from the standalone CLI (never `app/.venv`), and rebuild `Trunkline` when frontend assets change.
