---
title: Docker
description: Docker Compose deployment for macOS, Linux, and Windows (PowerShell), including container agent auth and SRT vs SBX notes.
---

The Docker Compose deployment runs two containers together:

| Container | Responsibility | Persistent host mounts |
|---|---|---|
| `octomate` | Core server, agents, channel connections, and storage (bundles `Git`, `Node.js`, `Claude Code`, and `Codex`) | `state/` → `/data`, `agent-home/` → `/home/octomate` |
| `trunkline` | Built Web UI + Nginx reverse proxy forwarding API, OAuth, hooks, MCP, and WebSockets to `octomate` | None |

Only `trunkline` publishes a loopback host port (`127.0.0.1:8000`); `octomate` stays internal to the Compose network, and `trunkline` holds no database or credential mounts.

:::caution[Keep replicas set to 1]
Octomate currently runs as one server instance per database (`replicas: 1`). Do not scale the `octomate` container horizontally yet. **Windows users:** Docker Desktop in Linux-container mode is the recommended path ([PowerShell steps below](#windows-powershell)).
:::

## 1. Prepare the deployment

### macOS and Linux (wizard)

Ensure `Git`, `uv`, and Docker Engine with Compose **2.24.0+** are installed. `Node.js` and the agent binaries are baked into the image, so they are not required on the host for server-driven sessions.

```sh
uv tool install octomate-cli
octomate service init --prepare --target docker
```

Choose a fresh directory, port `8000`, `Claude Code` or `Codex`, and `Trunkline`. (`DeepSeek Harness` requires a custom image with its binary.) To build from a local checkout instead of a release tag:

```sh
uv run --no-sync octomate service init --prepare --target docker --source "$PWD"
```

The generated directory layout is:

```text
<installation>/
  app/                 source used to build both images
  compose.yaml         two services, host loopback port, host UID/GID mounts
  state/
    config/            six YAML configuration files
    .env               generated salts (optional runtime env_file)
    CONFIGURATION.md   tailored checklist
    octomate.db        created during migration
    .octomate/         persistent user volumes, files, and working data
  agent-home/          persistent container home with agent logins
  logs/prepare.log     image build and generator logs
```

Run all subsequent `docker compose` commands from `<installation>/`.

### Windows (PowerShell)

Start [Docker Desktop for Windows](https://docs.docker.com/desktop/setup/install/windows-install/) in **Linux-container mode** with `Git` installed (no host Python or `uv` is needed):

```powershell
git clone https://github.com/kalynnka/octomate.git octomate-server
Set-Location octomate-server
New-Item -ItemType Directory state, agent-home
docker compose build
docker compose run --rm octomate python -m octomate_cli.deployment prepare --target docker --port 8000 --agent codex --channel trunkline
```

Replace `--agent codex` with `--agent claude` or pass both. Leave the container `user: "1000:1000"` as supplied; keep `state/` and `agent-home/` intact when updating the checkout.

## 2. Review configuration

Work through `state/CONFIGURATION.md` alongside [Server & Paths](/en/get-started/config/server/) and [Tentacles Registry](/en/get-started/config/tentacles/):

- Do not add a `type: trunkline` static-serving block — the dedicated `trunkline` Nginx container serves the built UI while the `octomate` container serves its `type: fastapi` API.
- The `octomate` Dockerfile defaults to `ARG OCTOMATE_EXTRAS=all` (installing all optional tentacle SDKs); pass `--build-arg OCTOMATE_EXTRAS=claude,codex` to build a slimmer image with only the integrations you enable.
- Set `auth.cookie_secure: false` in `state/config/auth.yaml` for initial local HTTP (`http://127.0.0.1:8000`), and restore `true` behind HTTPS.
- Compose loads `state/.env` automatically if present; remember YAML values take precedence over environment variables, so delete matching YAML placeholders if supplying secrets via `.env`.

Validate configuration without starting the service:

```sh
docker compose run --rm octomate python -m octomate_cli.deployment check
```

:::caution[Habitats inside containers (SRT vs SBX)]
Inside locked-down Docker runtimes, `srt` (Linux bubblewrap) requires unprivileged user namespaces or `SYS_ADMIN` capabilities that are frequently blocked by default. In containers, prefer `sbx` (out-of-process microVMs) or explicitly grant the Linux capabilities required for `srt`.
:::

## 3. Authenticate the agents

Log in **inside the container** so credentials persist under `agent-home/`. Rebuilding the image preserves `agent-home/`.

### Claude Code

```sh
docker compose run --rm octomate claude auth login
docker compose run --rm octomate claude auth status
```

For unattended auth, pass `ANTHROPIC_API_KEY` or a `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`) via the container environment — never bake secrets into the Dockerfile or build args.

### Codex

```sh
docker compose run --rm octomate codex -c 'cli_auth_credentials_store="file"' login --device-auth
docker compose run --rm octomate codex login status
```

Credentials are stored in `agent-home/.codex/auth.json`. For API-key login via stdin:

```sh
docker compose run --rm -e OPENAI_API_KEY octomate sh -c 'printenv OPENAI_API_KEY | codex login --with-api-key'
```

### Private Git repositories

Model credentials and Git credentials are separate. Mount a narrowly scoped Git credential or SSH key if agents need access to private repositories — the default Compose file never mounts your host `~/.ssh` or Docker socket.

## 4. Initialize the database and start

Confirm `/data/octomate.db` maps to `state/octomate.db`, then run migrations and bring up both containers:

```sh
docker compose run --rm octomate alembic -c /app/octomate/migrations/alembic.ini upgrade head
docker compose run --rm octomate alembic -c /app/octomate/migrations/alembic.ini current
docker compose up -d
docker compose logs --tail 100 octomate trunkline
```

Create your first invitation link (substitute your host port if changed):

```sh
docker compose exec octomate octomate service invite --url http://127.0.0.1:8000
```

Register, sign in, verify an agent reply in `Trunkline`, and confirm history persists across `docker compose restart`.

## 5. Daily operations

| Task | Command |
|---|---|
| Status | `docker compose ps` |
| Follow server logs | `docker compose logs -f octomate` |
| Follow web/proxy logs | `docker compose logs -f trunkline` |
| Restart server | `docker compose restart octomate` |
| Stop server | `docker compose stop octomate` |
| Rebuild images | `docker compose build` |
| Recreate with new images | `docker compose up -d` |
| Rebuild UI only | `docker compose build trunkline && docker compose up -d --no-deps trunkline` |

Before upgrading, stop the containers, back up `state/` and `agent-home/` together (preserving DB, auth salts, and OAuth keys), and run `Alembic` migrations explicitly — see [Upgrades & Backups](/en/get-started/operations/upgrading/). For remote access, pair with [Tailscale](/en/get-started/operations/networking/#tailscale-serve) and connect native agents via [Connect Local Agents](/en/get-started/clients/).
