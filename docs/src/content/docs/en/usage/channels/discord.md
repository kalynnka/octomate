---
title: Discord
description: Connect Discord via outbound Gateway WebSocket and REST with public/private threads, approvals, question modals, and optional OAuth profile linking.
---

`Discord` connects outbound over one Gateway WebSocket for events and button interactions, using REST to send, edit, attach files, open DMs, and create threads. No webhook or public interactions URL is required.

## App setup

In the [Discord Developer Portal](https://discord.com/developers/applications):

1. Create an application, add a bot user, and keep **Public Bot** off.
2. Under **Privileged Gateway Intents**, enable **Message Content** (leave Presence and Server Members off).
3. Under **OAuth2 → URL Generator**, select `bot` with `View Channels`, `Send Messages`, `Create Public Threads`, `Create Private Threads`, `Send Messages in Threads`, `Attach Files`, and `Read Message History`, then invite the bot to your server.
4. Copy **Bot → Token** as `bot_token`.

## Configuration

```yaml
tentacles:
  discord:
    type: discord
    agents: [inkling]
    mention_only: true
    stream:
      enabled: true          # off by default on Discord
      flush_interval: 0.2
```

```dotenv
OCTOMATE__TENTACLES__DISCORD__BOT_TOKEN=...
```

## Where messages land

| Discord surface | Octomate mapping | Reply location |
|---|---|---|
| Text channel message | Group chat room | New public thread under bot's reply |
| Message in a thread | That thread | Same thread |
| Private thread message | Private thread | Same private thread |
| Direct message | Direct message | Same DM |

Discord is the one platform where replying to a bot message satisfies `mention_only` in addition to `@`-mentions.

When **Teleporting** to a Discord text channel, private conversations open a **private thread** (containing you and the bot; server moderators with thread management permissions can still view it), shared conversations open a **public thread**, and forum channels always create a public post. Existing DMs cannot hold isolated new threads, so Teleport requires specifying a text or forum channel.

## Rendering and interactive cards

- With `stream.enabled: true`, replies stream via edited messages (rolling over at Discord's 2,000-character limit). Thinking, tool cards, and todo checklists are omitted on Discord.
- **Approvals** send one message per action with Approve/Deny buttons; **Questions** use interactive buttons/select menus plus an **Other** modal, backed by DB IDs so buttons survive restarts.
- **Artifact overviews** render as compact accent cards with an **Open artifact** link.

## Optional: Discord OAuth profile linking

Chat-based linking works out of the box. To also allow linking from `Trunkline`'s Profile page, add an `oauth:` block (`identify` scope only) and register `<callback_base_uri>/oauth/discord/callback`:

```yaml
tentacles:
  discord:
    type: discord
    oauth:
      client_id: "1234567890"
```

```dotenv
OCTOMATE__TENTACLES__DISCORD__OAUTH__CLIENT_SECRET=...
OCTOMATE__OAUTH__ENCRYPTION_KEY=...
```

## Limits

- Voice, reactions, slash commands, and rich embeds are out of scope.
- Only standard messages and replies are read (webhooks and other bots are ignored); only inbound image attachments are downloaded.
