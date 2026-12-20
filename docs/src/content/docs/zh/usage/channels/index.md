---
title: Channels
description: 对比 Octomate 内置 Channel Tentacle 的渲染能力、公共配置、Mention Gate、身份绑定与 Artifact 预览链接。
---

每个 `ChannelTentacle` 维护一条平台长连接，将入站事件翻译为核心消息，并按平台能力将 Agent 的实时运行过程渲染回去。Channel 按实例键名隔离 —— 配置两个 `lark` 块即运行两个独立机器人与各自 Thread 集合。

## 内置 Channel

| Channel | `type` | 传输方式 | 覆盖场景 |
|---|---|---|---|
| [Trunkline](/zh/usage/channels/trunkline/) | `trunkline` | HTTP + WebSocket | Web 工作台（私密 Thread、远程文件浏览、Diff、Artifacts、MCP Apps） |
| [Slack](/zh/usage/channels/slack/) | `slack` | 出站 Socket Mode | 频道、Thread、DM（可选开启 Slack MCP 工具） |
| [Lark / Feishu](/zh/usage/channels/lark/) | `lark` | 出站 WebSocket 长连接 | 群聊、话题、单聊（可选开启 Feishu MCP 工具） |
| [Discord](/zh/usage/channels/discord/) | `discord` | 出站 Gateway WebSocket + REST | 文字频道、公私 Thread、Forum、DM |
| [NapCat](/zh/usage/channels/napcat/) | `napcat` | OneBot 正向 WebSocket + HTTP | QQ 群聊与私聊 |

## 公共配置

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

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `agents` | 必填 | 已启用 Agent ID 列表；首项响应新对话，其余作为可选 Route |
| `enabled` | `true` | 禁用的 Channel 仍做配置校验，但启动时不建立连接 |
| `mention_only` | `true` | 在共享会话面上仅在被点名时响应 |
| `stream` | 因平台而异 | 流式渲染配置（`enabled`、`flush_interval`、`min_chars`、`max_chars`、`fold_threshold`）。`Slack`、`Lark`、`Trunkline` 默认开启；`Discord` 需显式开启；`NapCat` 不支持流式传输。 |
| `recap` | 16 条消息 / 每条 1000 字 | 在共享群聊触发 Kick 时附带的近期上下文窗口 |
| `mcp` | `false` | 以已绑定用户身份暴露该平台的 MCP 工具（支持 `Slack` 与 `Lark`） |

## Mention Gate 与身份绑定

- **私密与共享界面：** 私聊（以及 Slack DM 内的 Thread、Lark 单聊）不受 Mention Gate 限制。共享界面开启 `mention_only: true` 时，仅响应 `@`-mention、回复机器人消息（`Discord`），或已归属某个 Agent 的子 Thread 后续消息。
- **Visitor Profile：** 首次发言的外部平台用户会创建未归属的 Visitor Profile；将其绑定至 Octomate 账号即可解锁跨 Channel `Gateway`、统一 `History` 与个人 `MCP` Connector，见 [账号与 Token](/zh/get-started/operations/accounts/#绑定聊天平台-profile)。

## 能力渲染矩阵
| 能力 | Slack | Lark / Feishu | Discord | NapCat | Trunkline |
|---|---|---|---|---|---|
| 流式文本 | 原生 Stream | CardKit 流式卡片 | 消息编辑（可选） | 完成后一次性发送 | 实时逐事件流 |
| 思考与工具卡片 | 可折叠 Plan | 可折叠卡片 | 无 | 无 | 支持 |
| Todo 清单 | Plan 任务 | 实时更新卡片 | 无 | 附在最终回复末尾 | 支持 |
| 审批卡片 | 分页按钮消息 | 逐条审批卡片 | 逐条按钮消息 | 纯文本（前往 Trunkline 处理） | 支持 |
| 提问卡片 | 单条表单消息 | 单张表单卡片 | 按钮 + 弹窗 | 纯文本（前往 Trunkline 处理） | 支持 |
| MCP App Artifact | 卡片 + 打开按钮 | 卡片 + 打开按钮 | 卡片 + 打开按钮 | 文本摘要 + 链接 | 内联卡片 + 独立页 |
| 子 Thread | 支持 | 支持 | 公开与私密 Thread | 不支持 | 仅顶层 Thread |
| 私聊（DM） | 支持 | 支持 | 支持 | 支持 | 无 |

## IM 频道的 Artifact 预览
在 `config/octomate.yaml` 中配置 `Trunkline` Origin 后，`Slack`、`Lark`、`Discord` 与 `NapCat` 会在产出 `MCP App` 或 HTML 可视化时附带认证查看链接：

```yaml
artifacts:
  viewer_origin: https://octomate-app.example.com
```

打开链接始终要求以产物所有者账号登录，群聊中展示预览链接不会向他人授予访问权。完整字段见 [API 参考 → Channels Config](/zh/api/config/channels/)。
