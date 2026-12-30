---
title: Upgrades & Backups
description: Back up SQLite and secrets safely, rehearse Alembic migrations on a copy, and upgrade the CLI or server cleanly.
---

The operator CLI and the server upgrade independently:

| Command | Upgrades | Leaves untouched |
|---|---|---|
| `octomate upgrade` | Standalone `octomate-cli` (`uv tool upgrade`) | Server, its `.venv`, and database |
| `octomate service upgrade` | Managed macOS GUI service (release, deps, DB) | Standalone CLI |
| `octomate app upgrade` | Downloads and verifies the [Mac app and bundled core](/en/get-started/deploy/desktop/#upgrading-desktop) for manual installation | Running app, managed service and database |

The transcript WebSocket negotiates a wire protocol version on connect, so CLI and server package numbers do not need to match identically.

## What to back up

1. **Consistent SQLite snapshot** — never plain-copy an active `.db` file (pending WAL transactions can be lost). Use SQLite's online backup command:

   ```sh
   sqlite3 "$OCTOMATE_INSTALL_ROOT/octomate.db" \
     ".backup '$OCTOMATE_INSTALL_ROOT/backups/octomate-$(date +%F).sqlite3'"
   ```

2. **Config home & unregenerable secrets** — YAML files, service environment, and `.env`. Preserve your three `auth` salts (rotating invalidates all sessions and API keys) and `oauth.encryption_key` (required to decrypt stored OAuth grants).
3. **`.octomate/volumes/`** — holds user-owned `Project Volume`s, temporary chat `tree` volumes, reusable `environments/`, `attachments/`, and isolated `profiles/`; quiesce active agent runs before snapshotting.

## Safe Alembic migrations
`octomate service serve`, `start`, and `restart` **never** apply migrations automatically.

1. Confirm `OCTOMATE_DB_URL` with the [read-only path check](/en/get-started/config/server/#validate-without-starting).
2. Rehearse on a **copy** of your backup first (explicitly pointing `OCTOMATE_DB_URL` at the copy), then run `PRAGMA integrity_check;` and `PRAGMA foreign_key_check;`.
3. Only after a clean rehearsal, migrate the real database:

```sh
cd "$OCTOMATE_INSTALL_ROOT"
export OCTOMATE_HOME="$OCTOMATE_INSTALL_ROOT/config"
export OCTOMATE_DB_URL="sqlite+aiosqlite:///$OCTOMATE_INSTALL_ROOT/octomate.db"
"$OCTOMATE_INSTALL_ROOT/app/.venv/bin/alembic" \
  -c "$OCTOMATE_INSTALL_ROOT/app/octomate/migrations/alembic.ini" upgrade head
```

## macOS managed upgrade

Run `octomate service upgrade --check` to compare the managed checkout with the latest stable core release. This reads the checkout version and GitHub release list without stopping the service or opening its database. The upgrade itself also checks Git history before making changes.

Run `octomate service upgrade` from the **standalone** CLI (never `app/.venv`). It automatically:

1. Validates plist, config, and database target (refusing dirty local checkouts).
2. Resolves the latest stable `octomate-vX.Y.Z` tag (refusing downgrades or diverged history).
3. Stops the service and waits up to 30 seconds for its process group and port to exit.
4. Snapshots the database into `backups/`.
5. Checks out the release and syncs locked dependencies.
6. Rehearses pending migrations on a copy of the snapshot (`integrity_check` + `foreign_key_check`), then migrates the real database.
7. Starts the service and verifies protected endpoints.

For a locally hosted frontend, use `type: web` on the static host and keep the API channel ID unchanged. Rebuild the Octomate app from `$OCTOMATE_INSTALL_ROOT/app/app` and point `static_dir` at its `dist/` directory.

## Manual / Linux / Docker upgrades

1. Stop the server (`systemctl --user stop octomate.service` or `docker compose stop octomate`).
2. Take a consistent database backup and back up `config/` + secrets (or `state/` + `agent-home/` in Docker).
3. Fetch and check out the new `octomate-vX.Y.Z` tag, sync dependencies (`uv sync --locked --no-default-groups --extra all` — or your selected `--extra <name>` flags — or `docker compose build`).
4. Rehearse migrations on a backup copy, then run `alembic upgrade head` against the real database.
5. Rebuild `Trunkline`, restart the service, and verify sign-in, history, and a live agent reply.
