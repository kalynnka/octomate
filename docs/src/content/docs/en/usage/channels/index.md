---
title: Channels
description: Compare Octomate's built-in Channel Tentacles, shared settings, mention gating, identity linking, and artifact overviews.
---

Each `ChannelTentacle` maintains one platform connection, translates inbound events into core messages, and renders outbound runs in whatever visual form that platform supports. Channels are keyed by instance — two `lark` blocks run two independent bots and thread sets.

## Built-in channels

| Channel | `type` | Transport | Primary surfaces |
|---|---|---|---|
| [Trunkline](/en/usage/channels/trunkline/) | `trunkline` | HTTP + WebSocket | Web workbench (private threads, remote files, diffs, artifacts, MCP Apps) |
| [Slack](/en/usage/channels/slack/) | `slack` | Outbound Socket Mode | Channels, threads, DMs (+ optional Slack MCP tools) |
| [Lark / Feishu](/en/usage/channels/lark/) | `lark` | Outbound WebSocket long connection | Groups, threads, 1-on-1 chats (+ optional Feishu MCP tools) |
| [Discord](/en/usage/channels/discord/) | `discord` | Outbound Gateway WebSocket + REST | Text channels, public/private threads, forums, DMs |
| [NapCat](/en/usage/channels/napcat/) | `napcat` | OneBot forward WebSocket + HTTP | QQ group chats and DMs |

## Shared settings

```yaml
tentacles:
  slack:
    type: slack
    app_id: A0123456789
    agents: [inkling, claude]
    mention_only: true
    stream:
      flush_interval: 0.2
    recap:
      messages: 16
      characters: 1000
```

| Key | Default | Purpose |
|---|---|---|
| `agents` | required | Enabled agent IDs in route order; the first handles new conversations |
| `enabled` | `true` | Disabled channels stay validated without connecting |
| `mention_only` | `true` | On shared surfaces, answer only when addressed |
| `stream` | per platform | Streaming controls (`enabled`, `flush_interval`, `min_chars`, `max_chars`, `fold_threshold`). On by default for `Slack`, `Lark`, `Trunkline`; opt-in for `Discord`; unsupported on `NapCat`. |
| `recap` | 16 messages, 1000 chars | Recent room context handed to kicks in a shared chat room |
| `mcp` | `false` | Expose platform MCP tools acting as the linked user (`Slack` and `Lark`) |

## Mention gating and identity

- **Private vs shared surfaces:** Direct messages (and threads inside a Slack DM or Lark 1-on-1) are never mention-gated. On shared surfaces with `mention_only: true`, the bot responds to `@`-mentions, replies to its own messages (`Discord`), or follow-ups in a sub-thread already owned by an agent.
- **Visitor profiles:** First-time speakers get an unowned visitor profile. Linking it to an Octomate account unlocks cross-channel `Gateway` routing, unified `History`, and personal `MCP` connectors — see [Accounts & Tokens](/en/get-started/operations/accounts/#link-channel-profiles).

## Capability matrix
| Capability | Slack | Lark / Feishu | Discord | NapCat | Trunkline |
|---|---|---|---|---|---|
| Streaming text | Native stream | Streaming CardKit card | Message edits (opt-in) | Completed message | Live per-event stream |
| Thinking & tool cards | Folding plan | Collapsible cards | No | No | Yes |
| Todo checklists | Plan tasks | Patched card | No | Appended text | Yes |
| Approval cards | Paged buttons | One card per action | Buttons per action | Text only (answer in Trunkline) | Yes |
| Question cards | Single message form | Single card form | Buttons + modal | Text only (answer in Trunkline) | Yes |
| MCP App artifacts | Card + viewer button | Card + viewer button | Card + viewer button | Text overview + link | Inline cards + full page |
| Sub-threads | Yes | Yes | Public & private threads | No | Top-level threads only |
| Direct messages | Yes | Yes | Yes | Yes | No |

## Artifact overviews on IM channels
Configure your `Trunkline` origin in `config/octomate.yaml` so `Slack`, `Lark`, `Discord`, and `NapCat` post authenticated artifact viewer links whenever a run produces an `MCP App` or HTML visualization:

```yaml
artifacts:
  viewer_origin: https://octomate-app.example.com
```

Opening a link always requires signing in as the artifact's owner; posting an overview in a group does not share access with other members. Full fields: [API Reference → Channels Config](/en/api/config/channels/).
