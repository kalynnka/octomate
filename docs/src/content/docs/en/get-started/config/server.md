---
title: Server & Paths
description: Config home resolution, the six YAML files, YAML vs environment precedence, database URL, auth salts, OAuth keys, and named Habitats.
---

The **config home** is the directory containing your server's YAML files. All deployment guides set `OCTOMATE_HOME=<installation>/config` so the server and maintenance commands read the same configuration.

## Config home resolution

Octomate picks **one** config home — it never merges multiple directories:

| Priority | Directory | When it wins |
|---|---|---|
| 1 | `$OCTOMATE_HOME` | Set and non-empty (used verbatim with `~` expanded, even if empty or missing) |
| 2 | `./.octomate/config/` | Contains at least one of the six config files below |
| 3 | `~/.octomate/config/` | Fallback |

An empty `OCTOMATE_HOME` counts as unset. Persistent runtime storage (`.octomate/volumes/` and downloaded files) stays relative to the server's working directory rather than moving with `OCTOMATE_HOME`.

## The six YAML files

| File | Top-level keys | Purpose |
|---|---|---|
| `octomate.yaml` | `host`, `port`, `db_url`, `habitats`, `attachments`, `artifacts` | Network bind, DB fallback, named `Habitat` pools, attachment & artifact viewer settings |
| `tentacles.yaml` | `tentacles` | [Agents, Channels, and MCP Connectors](/en/get-started/config/tentacles/) |
| `auth.yaml` | `auth` | Sign-in salts, session cookies, API tokens, OAuth issuer |
| `providers.yaml` | `providers` | Model provider keys for [Inkling](/en/usage/agents/inkling/) |
| `observability.yaml` | `logging`, `logfire` | [Logging and tracing](/en/get-started/operations/observability/) |
| `oauth.yaml` | `oauth` | Profile linking and encrypted OAuth credentials |

Packaged commented templates live in `octomate/config/defaults/`. Top-level keys layer wholesale; nested fields keep sibling defaults. There is no live reload — restart Octomate after editing configuration.

## Precedence and secrets

Strongest first:

1. Direct Python arguments (used in tests).
2. Process environment variables (`OCTOMATE__` prefix with `__` between nested keys).
3. YAML files in `OCTOMATE_HOME`.
4. `.env` in the server's **working directory**.
5. Model field defaults.

```dotenv
OCTOMATE__TENTACLES__SLACK__BOT_TOKEN=xoxb-...
OCTOMATE__TENTACLES__SLACK__APP_TOKEN=xapp-...
OCTOMATE__OAUTH__ENCRYPTION_KEY=...
OCTOMATE__AUTH__ACCESS_TOKEN_SALT=...
```

:::caution[YAML overrides `.env`]
A key left in YAML overrides `.env`. When moving a secret into `.env`, delete the YAML placeholder (such as `FILL_IN_...`) so it does not silently shadow the real value. YAML does not interpolate `$VARIABLE`.
:::

## Database URL

`OCTOMATE_DB_URL` (note the **single** underscore before `DB`) resolves independently so `Alembic` migrations can run without loading the full deployment config:

1. `OCTOMATE_DB_URL` environment variable
2. `db_url:` in `octomate.yaml`
3. `.env`
4. Default: `sqlite+aiosqlite:///.octomate/octomate.db`

Always use an absolute path in deployments (four slashes for Unix absolute paths: `sqlite+aiosqlite:////srv/octomate/octomate.db`).

## Host, auth salts, and OAuth

Keep loopback bind in `config/octomate.yaml`:

```yaml
host: 127.0.0.1
port: 8000
```

Browser sign-in, invitations, and API keys require three independent random salts (`openssl rand -base64 32`): `OCTOMATE__AUTH__ACCESS_TOKEN_SALT`, `OCTOMATE__AUTH__REFRESH_TOKEN_SALT`, and `OCTOMATE__AUTH__API_KEY_SALT` (or their `auth.*` YAML keys). Keep them stable and back them up alongside the database. Set `auth.cookie_secure: false` for loopback HTTP and `true` behind HTTPS.

When enabling profile linking or OAuth MCP connectors, configure `config/oauth.yaml`:

```yaml
oauth:
  callback_base_uri: https://octomate.example.com   # origin only, no path
  authorization_lifetime: PT10M
```

Generate `oauth.encryption_key` (or `OCTOMATE__OAUTH__ENCRYPTION_KEY`) as URL-safe base64 of 32 random bytes (`openssl rand -base64 32 | tr '+/' '-_'`), preserving base64 padding, and back it up with your database.

## Named `Habitat`s (`habitats:`)

Every `Agent Tentacle` selects a named habitat via `habitat: <name>` (defaulting to `native`). Agents sharing a habitat name share one runtime pool per user. Declare habitats in `config/octomate.yaml`:

```yaml
habitats:
  native:
    provider: native
    reh_dir: /opt/vscodium-reh   # VSCodium REH 1.143.17232+ for Trunkline file browsing
  srt:
    provider: srt
    reh_dir: /opt/vscodium-reh
    denied_domains: []
  sbx:
    provider: sbx
    image: ghcr.io/example/octomate-sandbox@sha256:...
    cpus: 2
    memory_mib: 2048
    idle_timeout: 300
```

Before running managed `SRT` or `SBX` habitats, verify host prerequisites with the CLI:

```sh
octomate habitat setup srt --check    # macOS only; checks Node.js + @anthropic-ai/sandbox-runtime
octomate habitat setup sbx            # verifies SBX 0.51.0 and enforces ssh.agentForwardingEnabled=false
```

- **`SBX` mounts & telemetry:** inside an `SBX` guest, owner storage mounts under `/volumes` while files outside mounted volumes are ephemeral. `SBX` requires `sbx settings set ssh.agentForwardingEnabled false` so host SSH keys never leak across users. Export `SBX_NO_TELEMETRY=1` in the Octomate environment to disable Docker SBX CLI analytics.
- **Attachment limits & artifacts:** configure `attachments.max_file_size`, `attachments.max_message_size`, `attachments.max_http_body_size`, `attachments.max_files_per_message`, and `artifacts.viewer_origin` in `octomate.yaml`. Optional native client uploads (`upload_provider_files`, `upload_html_snapshots`) are opted in per machine via `[attachments]` in user-level CLI config (`~/.config/octomate/config.toml`).

## Validate without starting

Confirm your target database URL and validate every config file without opening a database or starting any tentacle:

```sh
cd "$OCTOMATE_INSTALL_ROOT"
printf '%s\n' "$OCTOMATE_DB_URL"
"$OCTOMATE_INSTALL_ROOT/app/.venv/bin/python" -m octomate_cli.deployment check
```

For every field's exact type and default, see [API Reference → Configuration](/en/api/config/).
