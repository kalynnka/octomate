---
title: Networking
description: Private-network-first access with Tailscale Serve, reverse proxy WebSocket requirements, and OAuth callback origins.
---

Start on `127.0.0.1:8000` until your account and local client work, then add private remote access for your other devices.

:::caution[Keep Octomate off the public internet]
Even with browser authentication and API keys enabled, public internet exposure is not recommended. Keep Octomate bound to loopback and expose it privately over `Tailscale`, a private VPN, or an SSH tunnel.
:::

## Traffic topology

```mermaid
flowchart LR
    Native["Native Agent + Tailer"] -->|HTTPS + WebSocket| Origin["Private HTTPS Origin"]
    Browser["Trunkline Browser"] -->|HTTPS + WebSocket| Origin
    Origin -->|Loopback HTTP| Server["Octomate Server"]
    Server -->|Outbound Sockets| Platforms["Slack · Lark · Discord"]
    Server -->|Provider APIs| Models["Harnesses & Models"]
```

Chat channels dial **outbound** (`Slack` Socket Mode, `Lark` long connection, `Discord` Gateway) and require no public inbound endpoint. Only your browser, remote native clients, and OAuth browser redirects need a reachable HTTPS origin.

## Tailscale Serve
[Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve) gives your loopback server a private HTTPS URL inside your tailnet (do **not** use Tailscale Funnel, which publishes publicly):

```sh
tailscale serve --bg http://127.0.0.1:8000
```

Set `auth.cookie_secure: true` and `auth.oauth_issuer_url` to that HTTPS origin in `config/auth.yaml`, restart Octomate, and point `Trunkline`, `octomate configure --url`, and `oauth.callback_base_uri` at the same origin.

## Custom private HTTPS reverse proxies (Caddy / Nginx)

Keep Octomate on `127.0.0.1:8000` behind your private HTTPS proxy and ensure every path below is forwarded cleanly on **one shared origin**:

| Path | Proxy requirement |
|---|---|
| `/` | `Trunkline` static assets and client-side SPA routes |
| `/api/...` | Forward cookies and `X-Octomate-Request` header on writes |
| `/api/trunkline/live` | Long-lived WebSocket upgrade (live thread stream) |
| `/hooks/<runtime>` | Authenticated `POST` requests |
| `/hooks/<runtime>/stream` | Long-lived WebSocket upgrade (transcript tailer) |
| `/mcp` | Streamable HTTP with `Authorization` and `X-Octomate-*` headers |
| `/.well-known/oauth-*` | OAuth authorization server & protected-resource discovery (required by `octomate login` and MCP OAuth) |
| `/oauth/...` | Exact authorization, token, revocation, and third-party callback paths and query strings |

Raise proxy read/idle timeouts on the WebSocket endpoints — aggressive timeouts look like a healthy session whose answers stop streaming. If your host uses an outbound proxy (`HTTPS_PROXY`), exclude loopback traffic via `NO_PROXY`.

## OAuth callbacks

Set `oauth.callback_base_uri` to the exact origin the authenticating browser reaches (no path). Register `<origin>/oauth/<tentacle-id>/callback` verbatim with each provider. A private tailnet origin works whenever the authenticating browser is on the tailnet and the provider allows the redirect URI.

## Remote verification checklist

1. Sign in via the final HTTPS origin and reload — session must persist.
2. Re-run the [anonymous HTTP checks](/en/get-started/deploy/manual/#7-run-and-verify) against the final origin (`401` on all protected routes).
3. Update remote `octomate configure --url ...`, run `octomate login`, reinstall MCP entries, send a native prompt, and confirm the full reply streams into `Trunkline` and `gateway_inspect` succeeds.
