---
title: Accounts & Tokens
description: Register accounts via invitations, issue scoped API keys, link channel profiles, and handle credential rotation.
---

Octomate keeps three credential categories strictly separate:

- **Your Octomate account** — owns linked channel profiles, cross-channel history, personal API keys, and authorized MCP connectors.
- **Harness logins** — let `Claude Code`, `Codex`, or `DeepSeek Harness` call their model providers under the service account.
- **Bot tokens** — connect Octomate to chat platforms (`Slack`, `Lark`, `Discord`, `NapCat`); owned by the deployment, not an individual user.

## Register the first account
Registration is invitation-only. From your installation root (with the server running):

```sh
cd "$OCTOMATE_INSTALL_ROOT"
export OCTOMATE_HOME="$OCTOMATE_INSTALL_ROOT/config"
export OCTOMATE_DB_URL="sqlite+aiosqlite:///$OCTOMATE_INSTALL_ROOT/octomate.db"
"$OCTOMATE_INSTALL_ROOT/app/.venv/bin/octomate" service invite --url http://127.0.0.1:8000
```

Open the printed link in a browser and register. The invitation token travels in the URL fragment (never logged in HTTP requests), only its hash is persisted, and each link expires after 7 days. Passwords require 11–1024 characters including lowercase, uppercase, digit, and non-whitespace symbol.

## Client OAuth authorization

**OAuth** is the recommended way to authorize `octomate-cli`, native harness MCP servers, and companion clients without copying static API keys. Set `auth.oauth_issuer_url` in `config/auth.yaml`:

```yaml
auth:
  oauth_issuer_url: https://octomate.example.com
  # oauth_ui_url: https://app.example.com   # Only needed if Trunkline runs on a separate origin
```

Then sign in from your client machine through your browser:

```sh
octomate configure --url https://octomate.example.com
octomate login          # grants hooks and acp scopes
octomate login --ssh    # optional: dedicated habitat:ssh grant for Habitat SSH
```

Native MCP installations (`octomate <runtime> mcp install`) also use OAuth by default so each harness owns and refreshes its own `mcp`-scoped credentials. Grants carry a 30-day rolling idle lifetime renewed on refresh and can be revoked anytime with `octomate logout` (or `octomate logout --ssh`).

## Issue a client token

For headless environments (such as CI) or servers without `auth.oauth_issuer_url`, sign in to `Trunkline`, open **Account**, and create a scoped API key:

| Scope | Grants access to |
|---|---|
| `hooks` | `/hooks/<runtime>` and transcript WebSocket streams |
| `mcp` | `/mcp` (Octomate MCP tools and proxied MCP connectors) |
| `acp` | Running native agents through [ACP](/en/usage/agents/acp/) |

API keys are displayed once and stay active until revoked or expired. Save the token on your client machine:

```sh
octomate configure --url https://octomate.example.com --token '<api-token>'
```

Pass `--api-key` to `octomate <runtime> mcp install` (or set `mcp_auth = "apikey"` in `cli.toml`). The underlying account endpoints (`POST /api/auth/api-keys`, `GET /api/auth/api-keys`, `DELETE /api/auth/api-keys/{id}`) use your browser session cookie and require `X-Octomate-Request: 1` on writes.

## Link channel profiles

When you first message a bot on `Slack`, `Lark`, or `Discord`, Octomate creates an unowned **visitor profile**. Linking it to your Octomate account unlocks cross-channel `Gateway` routing, unified `History` search, and your personal `MCP` connectors:

- **From chat:** ask your agent to link your profile (`oauth_link_profile`). Octomate sends a one-time link to your DM on that platform (never to a group). Open it, sign in, and confirm.
- **From Trunkline:** under **Profile**, connect `Slack` or `Discord` via platform OAuth (requires that channel's `oauth` config block; `Lark` links from chat only).

Both methods require `auth` and `oauth.callback_base_uri`. `Trunkline` itself is already your signed-in account and needs no linking.

## Rotation, recovery, and troubleshooting

- **Expired or lost OAuth device:** run `octomate logout` (or `octomate logout --ssh`) or revoke the grant in **Account**, then run `octomate login` again.
- **Leaked API key:** revoke in **Account**, issue a replacement, run `octomate configure --token ...`, and re-run `octomate <runtime> mcp install --api-key` (hooks pick up the new token automatically).
- **Password change:** invalidates all active browser sessions while keeping API keys active.
- **Forgotten password:** reset locally from the server installation root:

  ```sh
  "$OCTOMATE_INSTALL_ROOT/app/.venv/bin/octomate" service user reset-password --username alice
  ```

- **Auth salts:** rotating `access_token_salt`, `refresh_token_salt`, or `api_key_salt` invalidates every session or API key hashed with it — keep salts stable across backups and upgrades.
- **Login loop on HTTP:** set `auth.cookie_secure: false` for plain loopback HTTP (`true` behind HTTPS). Session cookies are `HttpOnly`, `SameSite=Strict`, scoped to `/api`, with 15-minute access tokens and 15-day sessions; browser writes require `X-Octomate-Request: 1` (same origin).
