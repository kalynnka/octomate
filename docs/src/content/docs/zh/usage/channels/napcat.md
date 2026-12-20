---
title: NapCat
description: 通过 OneBot NapCat 桥接接入 QQ 群聊与私聊（正向 WebSocket + HTTP）。
---

`NapCat` 基于 OneBot 协议接入 QQ：正向 WebSocket 接收事件，HTTP API 发送回复，支持群聊与私聊。

:::note[社区桥接说明]
`NapCat` 是面向 QQ 的社区 OneBot 桥接方案，与后续可能接入的官方 QQbot 相互独立。
:::

## 部署桥接服务

参照 [NapCat Docker](https://github.com/NapNeko/NapCat-Docker) 部署并挂载持久化卷（仓库 `docker-compose.yml` 中附带注释示例）：

1. 打开 `6099` 端口的 WebUI（Token 见容器启动日志）扫码登录并按提示设置密码。
2. 启用 `3002` 端口的 **HTTP Server** 与 `3001` 端口的**正向 WebSocket Server**，消息格式选 `array`，两端配置相同的 OneBot Access Token（关闭自身消息上报）。
3. 容器内监听 `0.0.0.0`，宿主机仅暴露在 `127.0.0.1` 或私有内网。

## 配置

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

若 Octomate 运行在 Docker 容器内，请将 `127.0.0.1` 替换为共享 Docker 网络中的服务名或宿主机地址。

## 行为与渲染

- **群聊**映射为群组 Chat Room（`mention_only: true` 时需 `@` 机器人）；**私聊**映射为 DM。引用回复保持原生形式，不创建子 Thread。
- **不支持作为 Teleport 目标：** QQ 无原生 Thread 结构，因此在目标选择器中显示为不可用。
- 回复完成后一次性发出（去除 Markdown 转为纯文本，末尾附最新 Todo 清单，图片/文件以原生附件发送）。
- **审批、提问与 Profile 绑定：** 以纯文本形式发送（群内触发绑定时链接发往私聊）；审批与提问需前往 [Trunkline](/zh/usage/channels/trunkline/) 处理。

## 限制

- 仅支持群聊与私聊（无子 Thread 或频道）。
- 不支持流式编辑、思考/工具卡片及交互按钮。
- 入站仅下载图片，不处理语音、视频、文件与表情回应事件。
