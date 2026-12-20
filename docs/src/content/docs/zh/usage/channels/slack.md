---
title: Slack
description: 通过 Socket Mode 接入 Slack，支持原生 Plan 流式卡片、分页审批、问答表单及可选的按用户授权 Slack MCP 工具。
---

`Slack` 采用出站 **Socket Mode** 长连接，无需暴露公网请求 URL 或 Webhook。

## 创建应用

在 [api.slack.com/apps](https://api.slack.com/apps) 创建应用并完成以下配置：

1. **Socket Mode：** 启用并签发包含 `connections:write` 的 App-Level Token（`xapp-...` → `app_token`）。
2. **Agents：** 开启 Agent 体验，支持在 DM 中以对话流交互。
3. **OAuth & Permissions（Bot Token Scopes）：** 添加 `chat:write`、`users:read`、`im:write`、`im:history`、`channels:history`、`groups:history`、`mpim:history`、`files:write`、`files:read`、`assistant:write`，以及用于读取频道名称与 Teleport 目标列表的 `channels:read`、`groups:read`。安装到 Workspace 获取 `xoxb-...`（`bot_token`）。
4. **Event Subscriptions：** 订阅 `message.channels`、`message.groups`、`message.im` 与 `message.mpim`。
5. **Interactivity & Shortcuts：** 打开开关（Socket Mode 无需填写 URL）。

在 **Basic Information** 复制 App ID 作为 `app_id`。

## 配置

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

## 会话映射

| Slack 场景 | Octomate 映射 | 回复位置 |
|---|---|---|
| 频道内 `@` 机器人的消息 | 以该消息为根的新 Thread | 该消息下的 Thread |
| 频道内其他消息 | 频道共享 Chat Room | `mention_only: true` 时不回复 |
| Thread 内回复 | 对应 Thread | 原 Thread 内 |
| 机器人 DM 顶层消息 | 以该消息为根的私密 Thread | 该消息下的 Thread |

Slack 流式接口仅支持 Thread，因此回复均落在 Thread 中；超出 Slack 单条字符上限的长文本自动转为 Markdown 附件上传。

## 渲染与交互卡片

- 在可折叠的 **Plan 流**（思考过程、工具调用与 Todo 清单）与流式正文之间交替呈现，并同步更新 Slack Assistant 状态栏。
- **审批**以分页按钮卡片展示；**提问**聚合为单条表单消息并统一提交。
- **Artifact 预览**以紧凑原生卡片呈现，附带跳转认证 `Trunkline` 查看器的 **Open** 按钮。

## 可选：以用户身份暴露 Slack MCP 工具
开启 `mcp: true` 并配置 `oauth:` 后，任意 Channel 上的 Agent 都可以**以已绑定用户身份**检索 Slack、读取频道与起草 Canvas（刻意不含 `chat:write`，发言仍通过 `gateway_send`）：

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

在 Slack 应用后台开启 **Slack Model Context Protocol (MCP) Server**，登记 `<callback_base_uri>/oauth/slack/callback` 并勾选所需 User Token Scopes。配置 `oauth` 后也可在 `Trunkline` 个人资料页直接绑定 Slack 身份。

## 限制

- Slack 单条流式消息在约 4.5 分钟后会轮换为下一条消息。
- 暂不注册 Slack 原生 Slash Command。
- 仅回复机器人消息而不 `@`-mention 不会触发 `mention_only`。
