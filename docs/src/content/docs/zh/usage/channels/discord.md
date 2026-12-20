---
title: Discord
description: 通过出站 Gateway WebSocket 与 REST 接入 Discord，支持公私 Thread、按钮审批、问答弹窗及可选的 OAuth Profile 绑定。
---

`Discord` 通过出站 Gateway WebSocket 接收消息与按钮交互，并通过 REST 发送/编辑消息、上传附件、打开 DM 和创建 Thread，无需公网 Webhook 或 Interactions URL。

## 创建应用

在 [Discord Developer Portal](https://discord.com/developers/applications) 完成配置：

1. 创建应用并添加 Bot 用户，关闭 **Public Bot**。
2. 在 **Privileged Gateway Intents** 中开启 **Message Content**（Presence 与 Server Members 保持关闭）。
3. 在 **OAuth2 → URL Generator** 中选择 `bot` Scope 并勾选 `View Channels`、`Send Messages`、`Create Public Threads`、`Create Private Threads`、`Send Messages in Threads`、`Attach Files` 与 `Read Message History`，打开链接将 Bot 邀请到你的服务器。
4. 复制 **Bot → Token** 作为 `bot_token`。

## 配置

```yaml
tentacles:
  discord:
    type: discord
    agents: [inkling]
    mention_only: true
    stream:
      enabled: true          # Discord 默认关闭流式编辑
      flush_interval: 0.2
```

```dotenv
OCTOMATE__TENTACLES__DISCORD__BOT_TOKEN=...
```

## 会话映射

| Discord 场景 | Octomate 映射 | 回复位置 |
|---|---|---|
| 文字频道消息 | 群组 Chat Room | 机器人回复下新建公开 Thread |
| Thread 内消息 | 对应 Thread | 原 Thread 内 |
| 私密 Thread 消息 | 私密 Thread | 原私密 Thread 内 |
| DM 私聊 | 私聊（DM） | 原 DM 内 |

Discord 上直接回复机器人消息同样满足 `mention_only` 条件（无需额外 `@`）。

**Teleport** 到 Discord 文字频道时，私密会话会开启**私密 Thread**（仅你与 Bot 成员，具备管理权限的服务器管理员仍可见），共享会话开启**公开 Thread**，Forum 频道始终创建公开帖子。已有 DM 无法创建独立子 Thread，因此 Teleport 需指定目标文字或 Forum 频道。

## 渲染与交互卡片

- 开启 `stream.enabled: true` 后通过编辑消息流式输出（超过 2,000 字符自动续发下一条）；Discord 不渲染思考过程、工具卡片与 Todo 清单。
- **审批**逐条发送 Approve/Deny 按钮消息；**提问**提供选项按钮/多选下拉及 **Other** 自由文本弹窗，交互凭据基于数据库 ID 跨重启有效。
- **Artifact 预览**以紧凑卡片呈现并附带 **Open artifact** 链接。

## 可选：Discord OAuth Profile 绑定

聊天内绑定开箱即用。如需同时在 `Trunkline` 个人资料页发起绑定，配置 `oauth:`（仅请求 `identify` Scope）并在后台登记 `<callback_base_uri>/oauth/discord/callback`：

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

## 限制

- 不支持语音、Reaction、原生 Slash Command 与复杂 Embed。
- 仅处理普通消息与回复（忽略 Webhook 与其他 Bot）；入站附件仅下载图片。
