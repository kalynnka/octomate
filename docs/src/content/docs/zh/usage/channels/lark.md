---
title: Lark / Feishu
description: 通过飞书 / Lark SDK 长连接接入，支持 CardKit 流式卡片、审批与问答表单以及可选的飞书托管 MCP 工具。
---

`Lark / Feishu` 使用 SDK **长连接 WebSocket** 主动出站，收发消息与卡片回调均无需公网回调地址。

## 创建应用

在 [飞书开放平台](https://open.feishu.cn/app)（或 Lark 国际版）创建企业自建应用：

1. 开启**机器人**能力。
2. 开通权限：`im:message`（含群聊与单聊消息接收）、`contact:user.base:readonly`、`im:resource`、`im:chat:readonly` 以及 **CardKit** 流式卡片相关权限。
3. 在**事件与回调**中选择**使用长连接接收事件**，订阅 `im.message.receive_v1` 与 `card.action.trigger`。
4. 发布应用版本并获取 `app_id` 与 `app_secret`。

## 配置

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

如需接入多个飞书应用，在 `tentacles:` 下配置多个 `type: lark` 条目即可。

## 会话映射

| 飞书场景 | Octomate 映射 | 回复位置 |
|---|---|---|
| 群聊消息 | 群组 Chat Room | 机器人回复下开启新话题（Thread） |
| 话题内回复 | 对应 Thread（以根消息 ID 标识） | 原话题内 |
| 机器人单聊 | 私聊（DM，以 `open_id` 标识） | 单聊内 |

Teleport 至飞书时可落到已绑定用户的单聊或用户与机器人共同所在的群聊。

## 渲染与交互卡片

- 回复通过 CardKit 流式卡片实时更新；思考过程、工具调用、Todo 与 Subagent 均以可折叠卡片呈现（若平台拒收卡片则回退为纯文本）。
- **审批**按动作逐条发送按钮卡片；**提问**聚合为单张表单卡片（支持单选/多选下拉与文本输入），提交按钮跨重启有效。
- **Artifact 预览**渲染为带 **Open artifact** 按钮的原生卡片，跳转至认证后的 `Trunkline` 页面。

## 可选：飞书托管 MCP 工具

复用同一套 `app_id` / `app_secret`，按用户授权暴露飞书远程 MCP 工具：

```yaml
tentacles:
  lark:
    type: lark
    mcp: true
    mcp_tools: [get-user]
    oauth:
      callback_base_uri: https://octomate.example.com
```

在应用**安全设置**中登记 `<callback_base_uri>/oauth/<tentacle-id>/callback`，在**用户身份权限**勾选 `oauth.scopes` 与所选 `mcp_tools` 所需权限，配置 `OCTOMATE__OAUTH__ENCRYPTION_KEY` 并发布版本。配置 `oauth` 后亦可在 `Trunkline` 个人资料页直接绑定飞书身份（不配置时也可在聊天中完成绑定）。

## 限制

- 飞书卡片 Markdown 不支持行内代码反引号渲染（Octomate 改用加粗呈现）。
- 若流式卡片收尾更新失败，卡片会锁定直至飞书约 10 分钟的自动超时。
- 仅回复机器人消息而不 `@`-mention 不会触发 `mention_only`。
