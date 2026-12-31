---
title: Desktop App (macOS)
description: First-class local deployment with the bundled macOS Desktop app — automatic agent discovery, background history import, guided Habitats, and local Telemetry & Config controls.
---

**Octomate Desktop** is Octomate's **Tier 1** local deployment: a standalone macOS application bundling the `Octomate` local service, an isolated `Python 3.14` runtime, and the prebuilt `Trunkline` workbench. Download the disk image, drag it into `/Applications`, and start working without installing `Python`, `uv`, or `pnpm`.

:::note[Sorry — Apple Silicon macOS only for now]
We apologize to Linux, Windows, and Intel Mac users: the packaged Desktop app currently ships for **macOS on Apple Silicon (`arm64`) only**. Cross-platform Desktop builds are not ready yet. In the meantime, use [Linux (`systemd`)](/en/get-started/deploy/linux/), [Docker Compose](/en/get-started/deploy/docker/) (including Windows via Docker Desktop), or [macOS Server (`LaunchAgent`)](/en/get-started/deploy/macos/) — every Tier 2 deployment serves the exact same `Trunkline` workbench in your browser.
:::

## 1. Download and install

1. Download the latest `Octomate-<version>-macos-arm64.dmg` (and optional `.sha256` checksum) from the `octomate-app-vX.Y.Z` release on [GitHub Releases](https://github.com/kalynnka/octomate/releases).
2. *(Optional)* Verify the checksum:

   ```sh
   shasum -a 256 -c Octomate-X.Y.Z-macos-arm64.dmg.sha256
   ```

3. Open the disk image and drag **Octomate.app** into **Applications**.

:::caution[First launch on macOS (ad-hoc signed)]
Current Desktop builds are **ad-hoc signed and not yet notarized by Apple**, so macOS Gatekeeper may block the first launch. If macOS warns that Octomate cannot be verified, open **System Settings → Privacy & Security**, scroll to the Security section, and click **Open Anyway**.
:::

## 2. First-run onboarding

Opening Octomate for the first time runs a short three-step setup window before launching `Trunkline`:

1. **Welcome** — Enter the name or nickname Octomate should greet you with. Desktop initializes a local-only, loopback passwordless owner account (`auth.local.enabled: true` in `config/auth.yaml`), so no invitation link or password is needed locally.
2. **Automatic agent discovery** — Octomate concurrently probes your Mac for installed `Codex`, `Claude Code`, and `DeepSeek` CLIs and existing sign-ins.
   - Detected signed-in agents start enabled and reuse your existing local logins and host profiles without copying credentials.
   - Unchecking a detected agent writes an `enabled: false` opt-out entry to `config/tentacles.yaml` so it stays disabled across restarts. Deleting that disabled block restores automatic discovery on the next launch.
   - Missing or signed-out CLIs show inline setup hints. You can still finish setup with zero agents detected, then sign in later and restart — or configure built-in `Inkling` using the bundled `configure-provider` skill.
3. **Background history import** — Choose how far back to copy past conversations from your selected agents (**Last 7 days**, **Last 30 days**, **All time**, or **Skip**).
   - Import runs concurrently in the background using the same `octomate <agent> import` CLI workflow while you work; original transcripts stay untouched.
   - Imported threads keep their historical timestamps quietly without flooding notifications. Track live conversation and message counts from the notification bell in the title bar.

### On-demand dependencies

After your selections, Desktop installs only the locked Python SDK wheels required by your enabled agents into `~/.octomate/dependencies/` (kept outside the signed `.app` bundle) using its bundled Python, preferring your installed host agent executables when present. Cached dependency groups are skipped on future launches, and a failed download offers **Try Again** without losing your selections.

Repeat launches skip setup completely and open directly into `Trunkline`.

### Add or change agents later

After installing and signing in to a supported CLI, choose **Settings → Agents → Rescan** in the local app. This repeats startup discovery and installs missing dependencies while you work. If the app finds a new agent, choose **Restart app** when you're ready to interrupt active runs and imports.

Rescan leaves disabled agents and manual entries unchanged. Configure [ACP agents](/en/usage/agents/acp/) in `tentacles.yaml`.

If you use GLM or CC Switch, follow the [Claude Code provider instructions](/en/usage/agents/claude-code/#use-glm-through-claude-code).

## 3. Built-in tour, guides, and bundled skills

- **Quick Tour & Feature Guides:** Your first visit runs a brief 5-step Quick Tour (`Threads & History`, `Ask Any Agent`, `Teleport & Summon`, `Files, Diffs & Timeline`, `Settings & Feature Guides`). Reopen **Feature Guides** anytime from the title bar (**Guides**, `⌘⇧/`) or **Help → Feature Guides**, or select **Help → Replay Quick Tour**. Brief first-visit tips also appear for Octomate-specific Settings sections (`Projects`, `Habitats`, `Agents`, `Providers`, `MCP Servers`, `Skills`, `Telemetry`).
- **Bundled `Octomate` Skill Pack:** Desktop pre-installs and updates a built-in **Octomate** pack under **Settings → Skills → Octomate** (readable directly in the UI even before an agent is connected):
  - `setup-habitat` — choose and set up `Native`, `SRT`, or `SBX` and execution modes (`workspace` vs `hosted`)
  - `configure-provider` — configure a model provider or set up `Inkling` when no external CLI is installed
  - `connect-agent` — connect `Codex`, `Claude Code`, or `DeepSeek` (including private sign-in inside hosted `SBX` VMs)
  - `diagnose-environment` — read-only troubleshooting across habitats, modes, and config validation

## 4. Habitats, Config, and Telemetry in Desktop

Desktop adds local controls inside `Trunkline` **Settings** that are intentionally hidden on shared Tier 2 servers:

- **Habitats (`Settings → Habitats`):** Lists `Native`, `SRT`, and `SBX` together.
  - `Native` works out of the box and automatically detects `VSCodium REH` (`1.143.17232+`) if installed under `~/.octomate/reh`, `~/.local/share/octomate/reh`, or `/opt/vscodium-reh` for workspace file browsing, search, and Git diff review.
  - Click **Install** on `SRT` or `SBX` for step-by-step prerequisites, copyable check commands using the bundled CLI (`/Applications/Octomate.app/Contents/Resources/python/bin/python3 -I -B -m octomate_cli.main`), and `octomate.yaml` snippets.
- **Config (`Settings → Config`):** Click **Open in Finder** to edit your active YAML files in `config/`, then click **Restart app…** to reload saved changes cleanly after confirmation.
- **Telemetry (`Settings → Telemetry`):** Mounted only in local Desktop mode via the `desktop` tentacle (never exposed on server deployments). Choose **Off**, **Logfire** (write token + optional base URL), or **OpenTelemetry (OTLP/HTTP)** (trace endpoint URL + optional headers), plus service identity and library instrumentation toggles. Non-secret settings save to `config/observability.yaml`; secrets (`LOGFIRE_TOKEN`, `OTEL_EXPORTER_OTLP_HEADERS`) stay local in `~/.octomate/.env` (`0600`) and apply on restart. See [Observability](/en/get-started/operations/observability/).

## 5. Data directory, upgrades, and backups

By default, Desktop stores all local state under `~/.octomate`. Set `OCTOMATE_DATA_ROOT` to an absolute path before launching if you want an isolated profile:

```sh
OCTOMATE_DATA_ROOT="$HOME/.octomate-work" /Applications/Octomate.app/Contents/MacOS/Octomate
```

| Path | Purpose |
|---|---|
| `config/` | Active YAML files (`auth.yaml`, `tentacles.yaml`, plus `octomate.yaml`, `observability.yaml`, `providers.yaml`, `oauth.yaml`) |
| `.env` | Auto-generated auth salts and optional local telemetry secrets (`0600`) |
| `octomate.db` | Local SQLite (WAL) database (`0600`) |
| `dependencies/` | Cached per-agent Python wheel groups installed on demand |
| `volumes/` | Persistent `Project Volume`s, temporary chat trees, environments, attachments, and `Profile`s |
| `electron/` | Scoped Electron session and browser profile |
| `logs/server.log` | Local service output and diagnostics |
| `app-version` | Tracks bundled `Octomate` Skill Pack updates across app releases |

### Upgrading Desktop

On Apple silicon, choose **Settings → Config → Updates** to set the release channel. The default follows your installed version until you make a choice. The app and CLI remember your choice across upgrades. **Stable** accepts stable releases only, **RC** also accepts release candidates, and **Beta** accepts all three.

Choose **Help → Check for Updates** to find the newest eligible version. If you switch from beta to stable and the latest stable version is older, you keep your current build until a newer stable release appears. Choose **Download** to verify the disk image against its SHA-256 checksum and reveal it in Finder.

The terminal uses the same preference. For example, to leave beta without starting a download, run `octomate app channel stable`.

| Command | Result |
|---|---|
| `octomate app channel` | Show the current channel without contacting GitHub. |
| `octomate app upgrade --check` | Check the current channel without downloading. |
| `octomate app upgrade --check --channel rc` | Preview RC and stable releases once, keeping your saved channel. |
| `octomate app upgrade --channel stable` | Save Stable and download a newer stable version if available. |
| `octomate app upgrade` | Download and verify the newest eligible image in `~/Downloads`. |

Both commands look for `/Applications/Octomate.app` by default. For another location, add `--path ~/Applications/Octomate.app`. The app and its bundled Python core update together.

Quit Octomate, back up `~/.octomate` (see [Upgrades & Backups](/en/get-started/operations/upgrading/)), and replace `/Applications/Octomate.app` with the newer `.dmg` release. On next launch, Desktop holds the single-replica lock, automatically migrates `octomate.db` forward to the bundled schema revision (refusing unknown or newer database versions without modifying the file), and refreshes the bundled `Octomate` Skill Pack.

## 6. Connecting Desktop to a remote server

You can also use the macOS Desktop app as a dedicated native window for an existing Tier 2 server without starting a local service by setting `OCTOMATE_DESKTOP_URL` to an HTTPS (or loopback HTTP) server URL:

```sh
OCTOMATE_DESKTOP_URL="https://octomate.example.com" /Applications/Octomate.app/Contents/MacOS/Octomate
```

In remote mode, Desktop skips local initialization and hides local-only **Config** and **Telemetry** settings.

## Next steps

- Need always-on remote access, team sharing, or IM channels (`Slack`, `Lark`, `Discord`, `NapCat`)? Compare tiers in [Deployment Tiers](/en/get-started/deployment-tiers/) or deploy a server with [macOS Server](/en/get-started/deploy/macos/), [Linux](/en/get-started/deploy/linux/), or [Docker](/en/get-started/deploy/docker/).
- Want to stream ongoing local CLI sessions or run bulk history imports from the terminal? See [Connect Local Agents](/en/get-started/clients/).
