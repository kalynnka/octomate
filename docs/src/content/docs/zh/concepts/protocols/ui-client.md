---
title: UI & Client Protocol
description: 构建 Web、桌面端、移动端或自定义 CLI 客户端的协议规范：传输与 Channel 身份分离、认证模型、先读账本再订 Nerve、以及沙箱化 MCP Apps。
---

本文定义面向 Octomate 构建用户界面或外部客户端（包括 `Trunkline`、规划中的 `Electron` 桌面端、移动端与自定义 CLI）的协议契约。

:::note[静态 REST API 文档暂缓]
当前挂载于 `/api/trunkline/...` 的接口正在演进为通用公开的 **Client API**（`/api/...`），静态 REST 文档将在接口稳定后生成。现阶段可直接访问运行中实例的 `/docs` 查看实时 OpenAPI Schema。
:::

## 1. Transport ≠ Channel Identity

```mermaid
flowchart TB
    Web["Trunkline Web"] --> REST["REST + WebSocket Transport"]
    Mobile["移动端 / 自定义客户端"] --> REST
    Desktop["桌面端 App (规划中)"] --> RPC["本地 RPC Transport (规划中)"]
    Desktop --> REST
    REST --> ClientChannel["共享 Client Channel Identity"]
    RPC --> ClientChannel
    ClientChannel --> Core["Octomate Core"]
```

数据库中的 `Thread` 与 `UserProfile` 唯一约束均依赖 `channel_tentacle_id`。因此 **REST + WebSocket** 与规划中的**本地 RPC** 属于不同传输方式，必须共享**同一个 Client Channel Identity** —— 用户从浏览器切到桌面端时应停留在同一条 `Thread` 与 `Conversation`，而非产生两套割裂身份。

## 2. 认证与授权模型

| 客户端类型 | 认证方式 | 写请求 CSRF 防护 |
|---|---|---|
| 同源浏览器（`Trunkline`） | 作用域为 `/api` 的 `HttpOnly`、`SameSite=Strict` Session Cookie | 必填 Header：`X-Octomate-Request: 1` |
| 原生配套应用 / 第三方客户端 | OAuth 2.0 浏览器授权（`auth.oauth_issuer_url`），签发分权 Bearer Token（`api:read`、`api:write`） | Bearer 鉴权（不使用 Cookie） |
| 本机 Agent CLI | 个人分权 API Key（`hooks`、`mcp`、`acp`） | Bearer 鉴权 |

`api:read` 仅允许读取会话、历史与实时活动，不可发消息或处理审批；`api:write` 允许发起对话、中断、执行操作与响应审批，不包含账号安全管理权限。

## 3. 先读账本、再订 WebSocket Nerve

由于 `Nerves.events` **绝不为离线读者缓存历史事件**，客户端打开 `Thread` 时需采用“先订阅、再读账本”的无间隙同步顺序：

1. **先通过 WebSocket 建立订阅：**
   - `/api/trunkline/live?thread_id=<id>&replay=batch`（或 `thread_key=<key>`）—— `Thread` 级实时事件流。服务端会在完成 WebSocket 握手**之前**先订阅该 `ThreadTopic`，并按 `replay=false | true | batch` 回放进行中任务的快照。
   - `/api/trunkline/live/user` —— `UserTopic` 通知流（跨所有已绑定 `Channel` 的 `Thread` 列表更新、标题变更与新会话提醒；不做回放）。
   - `/api/trunkline/live/activity` —— 跨 `Thread` 的轻量级活跃运行状态流。
2. **握手完成后立即通过 HTTP 回补持久化账本：** 拉取 `Thread` 列表（`GET /api/trunkline/threads`）、目标 `Thread` 详情（`GET /api/trunkline/threads/{thread_id}`）、历史消息与待处理 Action Batch。已完成的 `Run` 来自 HTTP，正在执行的增量由 WebSocket 衔接，两次调用之间不会丢失事件。
3. **断线重连回补：** 当 WebSocket 断开或因消费过慢被服务端关闭时，重新建立订阅并重新通过 HTTP 拉取目标 `Thread` 账本，不要假设未丢失增量。

## 4. 客户端核心能力约定

- **对话与中断：** 提交用户消息或带幂等 `delivery_id` 的显式命令（`POST /api/commands/execute`），并通过 `POST /api/trunkline/threads/{thread_id}/interrupt` 触发协作式中断。
- **Gateway 操作：** 查询可执行操作（`GET /api/trunkline/threads/{thread_id}/operations`）、逐级浏览目标并调用 `POST .../teleport` 或 `POST .../summon`。
- **审批与提问：** 每个待处理 Action Batch 仅允许提交一次，并监听 `Nerves.events` 在其他 Channel 已响应时同步更新状态。
- **Workspace、远程文件与 REH：** 远程浏览 `Habitat` 文件与 Git Diff，将重度代码编辑通过 `REH` 移交用户本地 IDE，避免在客户端中重复构建完整 IDE。
- **沙箱化 `MCP Apps` 与 HTML 产物：** 在严格沙箱化的 Frame 中渲染 `McpAppArtifact` 与 `HtmlArtifact`，并严格校验当前登录者即产物所有者。

动手接入见 [开发 UI / Client](/zh/extend/guides/ui-client/)。
