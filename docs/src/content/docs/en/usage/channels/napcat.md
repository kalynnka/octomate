---
title: NapCat
description: Connect QQ group chats and DMs through the OneBot NapCat bridge over forward WebSocket and HTTP.
---

`NapCat` connects through OneBot — a forward WebSocket receives events and an HTTP API sends replies to QQ group chats and DMs.

:::note[Community bridge]
`NapCat` is a community OneBot bridge for QQ, separate from any planned official QQbot integration.
:::

## Bridge setup

Deploy [NapCat Docker](https://github.com/NapNeko/NapCat-Docker) with persistent volumes (see the commented `napcat` service in `docker-compose.yml`):

1. Open the WebUI on port `6099` (token from container logs) and scan the QR code to sign in.
2. Enable an **HTTP server** on port `3002` and a **forward WebSocket server** on port `3001`, using `array` message format and the same OneBot access token on both (leave self-message reporting off).
3. Bind both ports to `0.0.0.0` inside the container while keeping host exposure restricted to localhost or a private network.

## Configuration

```yaml
tentacles:
  napcat:
    type: napcat
    enabled: true
    agents: [inkling]
    ws_url: ws://127.0.0.1:3001
    http_url: http://127.0.0.1:3002
    mention_only: true
    stream:
      enabled: false
```

```dotenv
OCTOMATE__TENTACLES__NAPCAT__ACCESS_TOKEN=...
```

When Octomate runs inside Docker, replace `127.0.0.1` with the NapCat Compose service name or host address.

## Behavior and rendering

- **Group chats** map to group chat rooms (requiring `@`-mentions under `mention_only: true`); **private chats** map to DMs. Quoted replies stay native without creating sub-threads.
- **No Teleport target:** QQ has no native threads, so `NapCat` appears disabled as a Teleport destination.
- Replies arrive once complete with Markdown stripped to plain text, the latest todo checklist appended, and images/files sent as native attachments.
- **Approvals, questions, and profile linking:** rendered as plain text (links delivered to DM when triggered from a group); answer pending approvals and questions in [Trunkline](/en/usage/channels/trunkline/).

## Limits

- Group chats and DMs only (no sub-threads or guild channels).
- No streaming edits, thinking/tool cards, or interactive buttons.
- Inbound voice, video, files, and reaction events are ignored (inbound images are supported).
