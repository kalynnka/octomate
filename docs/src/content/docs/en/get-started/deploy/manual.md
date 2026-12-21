---
title: Manual Setup
description: Install Octomate from a release checkout, configure files by hand, and run the server in the foreground.
---

Use this guide to deploy from a release checkout and run Octomate in the foreground or under your own process supervisor. Commands below assume a Unix shell.

## Installation layout

Keep one dedicated directory owned by the server account, separate from any development checkout:

```text
<installation>/
  app/                     release checkout and its .venv
  config/                  six YAML files (OCTOMATE_HOME)
  .env                     optional local settings and secrets
  octomate.db              SQLite database
  .octomate/               persistent volumes, profiles, and downloaded files
  control/                 service-control files
  backups/                 database snapshots
  logs/                    service logs
```

Always run server and maintenance commands with `<installation>/` as the working directory. `OCTOMATE_HOME` selects configuration; `.octomate/` working data follows the current working directory. (`OCTOMATE_INSTALL_ROOT` below is a shell convenience variable — Octomate does not read it.)

## 1. Create the installation

Install the [Requirements](/en/get-started/deploy/requirements/), log your agent in as the server account, and install the standalone CLI:

```sh
uv tool install octomate-cli
octomate --version
```

Replace `octomate-vX.Y.Z` with a server release tag from [GitHub Releases](https://github.com/kalynnka/octomate/releases):

```sh
export OCTOMATE_INSTALL_ROOT="$HOME/.local/share/octomate-server"
mkdir -p "$HOME/.local/share"
mkdir -m 700 "$OCTOMATE_INSTALL_ROOT"
cd "$OCTOMATE_INSTALL_ROOT"
mkdir config control backups logs
git clone --branch 'octomate-vX.Y.Z' --depth 1 https://github.com/kalynnka/octomate.git app
uv sync --locked --no-default-groups --extra all --project "$OCTOMATE_INSTALL_ROOT/app" --python 3.13
```

Keep the full checkout (including `cli/` and `protocol/`). `--no-default-groups` installs runtime dependencies without dev or docs groups. Replace `--extra all` with individual extras (e.g. `--extra claude --extra codex`) from `codex`, `claude`, `inkling`, `lark`, `discord`, `slack` to install only the integrations you enable.

## 2. Set the service context

Export these in every setup shell:

```sh
export OCTOMATE_HOME="$OCTOMATE_INSTALL_ROOT/config"
export OCTOMATE_DB_URL="sqlite+aiosqlite:///$OCTOMATE_INSTALL_ROOT/octomate.db"
cd "$OCTOMATE_INSTALL_ROOT"
```

Note the four slashes in `sqlite+aiosqlite:////...` once the absolute path expands, and the single underscore in `OCTOMATE_DB_URL`.

## 3. Generate or copy configuration

### Option A: Run the configuration generator

```sh
"$OCTOMATE_INSTALL_ROOT/app/.venv/bin/python" -m octomate_cli.deployment prepare \
  --target manual --port 8000 --agent claude --channel trunkline
```

Repeat `--agent` (`claude`, `codex`, or experimental `deepseek`) or `--channel` (`trunkline`, `slack`, `lark`, `discord`) as needed. The generator writes six YAML files, fresh auth salts in `.env`, and `CONFIGURATION.md`, refusing to overwrite an existing config directory or `.env`.

### Option B: Copy the packaged templates

```sh
cp -n "$OCTOMATE_INSTALL_ROOT/app/octomate/config/defaults/"*.yaml "$OCTOMATE_HOME/"
```

Uncomment the sections you need and supply three independently generated auth salts (see [Server & Paths](/en/get-started/config/server/)).

## 4. Review configuration

- **`config/octomate.yaml`** — keep `host: 127.0.0.1` and `port: 8000`.
- **`config/auth.yaml`** — set `auth.cookie_secure: false` for loopback HTTP; restore `true` behind HTTPS.
- **`config/tentacles.yaml`** — keep one agent (`default` for `Claude Code`, `user_review` for `Codex`) and `trunkline` enabled; see [Tentacles Registry](/en/get-started/config/tentacles/).
- **Optional files** — `providers.yaml` (for `Inkling`), `oauth.yaml` (for profile linking and OAuth MCP connectors), and `observability.yaml` can stay at defaults for your first run.

## 5. Validate and initialize the database
Run the [read-only configuration check](/en/get-started/config/server/#validate-without-starting) and confirm `OCTOMATE_DB_URL` points to `<installation>/octomate.db`.

:::caution[This command writes to the database]
Only run directly against a new database. For existing installations, stop the server and follow [Upgrades & Backups](/en/get-started/operations/upgrading/).
:::

```sh
"$OCTOMATE_INSTALL_ROOT/app/.venv/bin/alembic" \
  -c "$OCTOMATE_INSTALL_ROOT/app/octomate/migrations/alembic.ini" upgrade head
"$OCTOMATE_INSTALL_ROOT/app/.venv/bin/alembic" \
  -c "$OCTOMATE_INSTALL_ROOT/app/octomate/migrations/alembic.ini" current
```

Server startup never applies migrations automatically.

## 6. Build Trunkline
```sh
cd "$OCTOMATE_INSTALL_ROOT/app/trunkline"
pnpm install --frozen-lockfile
pnpm build
cd "$OCTOMATE_INSTALL_ROOT"
```

Add a `type: trunkline` block with the absolute `static_dir` to `config/tentacles.yaml` alongside your `type: fastapi` console channel:

```yaml
  trunkline:
    type: fastapi
    agents: [claude]
  trunkline_web:
    type: trunkline
    static_dir: /home/alice/.local/share/octomate-server/app/trunkline/dist
```

Without the `type: trunkline` block, the `type: fastapi` API runs normally but the web bundle is not served.

## 7. Run and verify
Start Octomate in the foreground:

```sh
"$OCTOMATE_INSTALL_ROOT/app/.venv/bin/octomate" service serve
```

In a second terminal, verify anonymous access is rejected (`401`) on enabled protected routes (substitute `/hooks/codex` or `/hooks/deepseek` as appropriate):

```sh
curl -i http://127.0.0.1:8000/api/trunkline/health
curl -i -X POST http://127.0.0.1:8000/mcp \
  -H 'Content-Type: application/json' -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
curl -i -X POST http://127.0.0.1:8000/hooks/claude \
  -H 'Content-Type: application/json' -d '{}'
```

Each enabled protected route must answer **401** without credentials (`503` indicates account auth is not configured). Next, [create your account](/en/get-started/operations/accounts/), verify a driven reply in `Trunkline`, connect your [local agents](/en/get-started/clients/), and place the server under a supervisor with the exact same account, working directory, and environment.
