---
title: Lark / Feishu
description: Connect Lark or Feishu over SDK long connections with CardKit streaming cards, approvals, questions, and optional Feishu MCP tools.
---

`Lark / Feishu` connects outbound over the SDK's **long connection WebSocket** — no public callback URL is required for chat or card actions.

## App setup

Create a self-built app in the [Feishu Open Platform](https://open.feishu.cn/app) (or Lark equivalent):

1. Enable the **Bot** capability.
2. Grant permissions: `im:message` (plus group & 1-on-1 receive scopes), `contact:user.base:readonly`, `im:resource`, `im:chat:readonly`, and **CardKit** streaming card permissions.
3. Under **Event Subscriptions**, choose **Long Connection** and subscribe to `im.message.receive_v1` and `card.action.trigger`.
4. Publish a version and copy `app_id` and `app_secret`.

## Configuration

```yaml
tentacles:
  lark:
    type: lark
    app_id: cli_...
    agents: [inkling, claude]
```

```dotenv
OCTOMATE__TENTACLES__LARK__APP_SECRET=...
```

Declare multiple `type: lark` keys if you run multiple apps.

## Where messages land

| Lark surface | Octomate mapping | Reply location |
|---|---|---|
| Group message | Group chat room | New thread under a bot reply |
| Reply in a thread | That thread (keyed by root message ID) | Same thread |
| 1-on-1 chat | Direct message (keyed by `open_id`) | Same chat |

Teleport into Lark opens a thread in the linked user's 1-on-1 chat or a shared group where both the user and bot are members.

## Rendering and interactive cards

- Answers stream live into CardKit streaming cards; thinking blocks, tool calls, todos, and subagent runs render as live collapsible cards (falling back to plain text if Lark rejects card rendering).
- **Approvals** send one card per action; **Questions** render one multi-question card with dropdowns, text inputs, and a single Submit button that survives restarts.
- **Artifact overviews** render as native cards with an **Open artifact** button linking to `Trunkline`.

## Optional: Feishu hosted MCP tools

Reuse the same `app_id` / `app_secret` to expose Feishu's hosted remote MCP tools per authorized user:

```yaml
tentacles:
  lark:
    type: lark
    mcp: true
    mcp_tools: [get-user]
    oauth:
      callback_base_uri: https://octomate.example.com
```

Register the OAuth callback URL (`<callback_base_uri>/oauth/<tentacle-id>/callback`) in **Security Settings**, enable the matching **User Identity Permissions** matching `oauth.scopes`, set `OCTOMATE__OAUTH__ENCRYPTION_KEY`, and publish the app. Configuring `oauth` also enables profile linking from `Trunkline`'s Profile page (chat-based linking works without it).

## Limits

- Lark card Markdown does not render inline code spans reliably (Octomate highlights inline code in bold).
- A streaming card whose closing patch fails stays locked until Lark's ~10-minute timeout.
- Replying to a bot message without `@`-mentioning does not satisfy `mention_only`.
