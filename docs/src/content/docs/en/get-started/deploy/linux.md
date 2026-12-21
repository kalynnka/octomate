---
title: Linux
description: Run Octomate on Linux as a systemd --user service under the account that owns your agent logins.
---

Linux uses the same configuration wizard as macOS and runs Octomate as a **`systemd --user` service** under the account that owns your agent logins. No desktop GUI session is required.

:::note[Deployment verification status]
macOS is currently the only platform tested end to end with live agents. Linux preparation is covered by automated tests; verify your chosen agents and channels on your host before relying on unattended operation.
:::

## 1. Prepare the installation

Install the [Requirements](/en/get-started/deploy/requirements/) (including `Node.js` and `pnpm` if you want `Trunkline`) and log your agents in as the service account without `sudo`:

```sh
uv tool install octomate-cli
octomate service init --prepare --target systemd
```

On Linux, `systemd` is the default target. The wizard installs the selected release, generates the six YAML configuration files, validates their structure, and writes a draft `control/octomate.service` without installing the unit, starting the server, or creating a database.

To prepare from a local development checkout before a release ships:

```sh
uv run --no-sync octomate service init --prepare --target systemd --source "$PWD"
```

Choose an installation directory outside the checkout. On distributions without `systemd`, pass `--target manual` and follow [Manual Setup](/en/get-started/deploy/manual/).

## 2. Review configuration

In a fresh shell, export your installation paths:

```sh
export OCTOMATE_INSTALL_ROOT="$HOME/.local/share/octomate-server"
export OCTOMATE_HOME="$OCTOMATE_INSTALL_ROOT/config"
export OCTOMATE_DB_URL="sqlite+aiosqlite:///$OCTOMATE_INSTALL_ROOT/octomate.db"
cd "$OCTOMATE_INSTALL_ROOT"
```

Complete `CONFIGURATION.md` alongside [Server & Paths](/en/get-started/config/server/) and [Tentacles Registry](/en/get-started/config/tentacles/). Keep `host: 127.0.0.1`, set `auth.cookie_secure: false` for initial local HTTP, and restore `true` behind HTTPS.

Because `systemd --user` units do not inherit interactive shell exports, inspect `Environment=` entries in `control/octomate.service` if you pass secrets via environment variables.

Recheck saved files without modifying them:

```sh
octomate service init --prepare --target systemd --root "$OCTOMATE_INSTALL_ROOT"
```

## 3. Complete the first foreground run

Follow the shared steps in [Manual Setup](/en/get-started/deploy/manual/) in order:

1. [Validate and initialize the database](/en/get-started/deploy/manual/#5-validate-and-initialize-the-database).
2. [Build Trunkline](/en/get-started/deploy/manual/#6-build-trunkline) and add a `type: trunkline` block with `static_dir`.
3. [Run and verify](/en/get-started/deploy/manual/#7-run-and-verify), then [register your first account](/en/get-started/operations/accounts/#register-the-first-account).
4. Confirm a live reply from your selected agent in `Trunkline`.

For headless `Codex` sign-in on a Linux server, use its device-code flow (`codex login --device-auth`).

## 4. Install the systemd user service

Stop the foreground process (`Ctrl+C`), review `control/octomate.service`, and verify `~/.config/systemd/user/octomate.service` is not already owned by another installation:

```sh
mkdir -p "$HOME/.config/systemd/user"
cp -n "$OCTOMATE_INSTALL_ROOT/control/octomate.service" \
  "$HOME/.config/systemd/user/octomate.service"
systemctl --user daemon-reload
systemctl --user enable --now octomate.service
systemctl --user status octomate.service
```

To allow the user service to start on boot and keep running after SSH logout, enable lingering:

```sh
loginctl enable-linger "$USER"
```

:::note[Desktop keyrings and lingering]
Your distribution may require administrator privileges to enable lingering. Lingering keeps the service running without a login session, but it does **not** unlock a desktop keyring; prefer file-backed credentials or explicit service environment variables for unattended servers.
:::

## 5. Daily commands

| Task | Command |
|---|---|
| Status | `systemctl --user status octomate.service` |
| Follow logs | `journalctl --user -u octomate.service -f` |
| Restart | `systemctl --user restart octomate.service` |
| Stop | `systemctl --user stop octomate.service` |
| Disable on boot | `systemctl --user disable --now octomate.service` |

The CLI's `service start` / `stop` / `restart` / `upgrade` subcommands target macOS `LaunchAgent`s. Manage Linux units with `systemctl --user` and follow [Upgrades & Backups](/en/get-started/operations/upgrading/) for manual upgrades. Next, connect your native agents via [Connect Local Agents](/en/get-started/clients/) and expose remote access privately with [Tailscale](/en/get-started/operations/networking/#tailscale-serve).
