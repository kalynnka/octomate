---
title: Slack
description: Connect Slack via Socket Mode with native plan streaming, paged approvals, question forms, and optional per-user Slack MCP tools.
---

`Slack` connects outbound over **Socket Mode** — no public request URL or inbound webhook is required.

## App setup

Create an app in [api.slack.com/apps](https://api.slack.com/apps):

1. **Socket Mode:** enable it and generate an app-level token with `connections:write` (`xapp-...` → `app_token`).
2. **Agents:** enable the agent experience for DM threads.
3. **OAuth & Permissions (Bot Token Scopes):** add `chat:write`, `users:read`, `im:write`, `im:history`, `channels:history`, `groups:history`, `mpim:history`, `files:write`, `files:read`, `assistant:write`, plus `channels:read` and `groups:read` (for channel names and Teleport destination browsing). Install to your workspace (`xoxb-...` → `bot_token`).
4. **Event Subscriptions:** subscribe bot events `message.channels`, `message.groups`, `message.im`, and `message.mpim`.
5. **Interactivity & Shortcuts:** enable (no URL required under Socket Mode).

Copy the App ID from **Basic Information** as `app_id`.

## Configuration

```yaml
tentacles:
  slack:
    type: slack
    app_id: A0123456789
    agents: [inkling, claude]
    mention_only: true
```

```dotenv
OCTOMATE__TENTACLES__SLACK__BOT_TOKEN=xoxb-...
OCTOMATE__TENTACLES__SLACK__APP_TOKEN=xapp-...
```

## Where messages land

| Slack surface | Octomate mapping | Reply location |
|---|---|---|
| Channel message `@`-mentioning the bot | New thread rooted at that message | Thread under that message |
| Other channel messages | Channel's shared chat room | Silent when `mention_only: true` |
| Reply inside a thread | That thread | Same thread |
| Root message in bot DM | Private thread rooted at that message | Thread under your message |

Slack's streaming API requires a thread, so replies always live inside threads. Very long responses past Slack's character limit upload as a Markdown file attachment.

## Rendering and interactive cards

- Alternates between a collapsible **plan stream** (thinking, tool calls, and todo checklists) and streamed answer text, updating the Slack assistant status line (`Thinking`, `Writing the response`, `Input requested`).
- **Approvals** render as paged interactive messages with Approve/Deny buttons; **Questions** render as one multi-question form with a single Submit.
- **Artifact overviews** render as compact native cards with an **Open** button linking to the authenticated `Trunkline` viewer.

## Optional: Slack MCP tools acting as the user
With `mcp: true` and an `oauth:` block, agents on any channel can search Slack, read threads, and draft canvases **as the linked user** (without `chat:write` — posting still goes through `gateway_send`):

```yaml
tentacles:
  slack:
    type: slack
    mcp: true
    oauth:
      client_id: "123.456"
      callback_base_uri: https://octomate.example.com
```

```dotenv
OCTOMATE__TENTACLES__SLACK__OAUTH__CLIENT_SECRET=...
OCTOMATE__OAUTH__ENCRYPTION_KEY=...
```

Enable **Slack Model Context Protocol (MCP) Server** in your Slack app settings, register `<callback_base_uri>/oauth/slack/callback`, and add the required User Token Scopes. Configuring `oauth` also enables profile linking from `Trunkline`'s Profile page.

## Limits

- Individual Slack streams rotate after ~4.5 minutes (long responses split across messages).
- Slack slash commands are not registered.
- Replying to a bot message without `@`-mentioning does not trigger `mention_only`.
