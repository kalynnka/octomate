---
title: 开发 UI / Client
description: 基于 Octomate HTTP 与 WebSocket 客户端接口构建 Web、桌面端、移动端或自定义 CLI 客户端的实践指南。
---

本指南介绍如何基于与 `Trunkline` 相同的 HTTP 与 WebSocket 接口，为 Octomate 接入自定义客户端（Web 工作台、桌面应用、移动端或 CLI 工具）。

开发前建议先阅读 [UI & Client Protocol](/zh/concepts/protocols/ui-client/)，了解传输方式与 `Channel` 身份分离、认证作用域等架构约束。

:::note[实时 OpenAPI Schema]
`/api/trunkline/...` 正在演进为通用公开的客户端 API。实际请求与响应字段请直接以运行中 Octomate 实例的 `/docs`（OpenAPI 文档）为准，避免硬编码未核对的字段结构。
:::

## 1. 客户端认证

根据运行形态选择对应的认证链路：

| 客户端形态 | 认证方式 | 写请求必填 Header |
|---|---|---|
| 同源 Web 应用 | 通过 `/api/auth/login` 获取作用域为 `/api` 的 `HttpOnly`、`SameSite=Strict` Cookie | `X-Octomate-Request: 1` |
| 原生桌面端 / 移动端 / 第三方客户端 | 面向 `auth.oauth_issuer_url` 走 OAuth 2.0 Authorization Code + PKCE，按需申请 `api:read` / `api:write` | `Authorization: Bearer <token>` |

原生应用切勿在磁盘明文保存用户密码；OAuth Refresh Token 应存入系统凭据库（macOS Keychain / Windows Credential Manager / Linux Secret Service）。

## 2. 初始化目录与身份信息

认证成功后，请求以下目录接口初始化客户端界面：

- `GET /api/trunkline/profile` —— 当前用户 Profile 与已绑定的各渠道账号。
- `GET /api/trunkline/agents` —— 已启用的 `AgentTentacle` 列表、可用 Model、Effort 档位与 Permission Mode。
- `GET /api/trunkline/channels` —— 已启用的 `ChannelTentacle` 及其 `Surface` 能力。
- `GET /api/trunkline/routes` —— 可用路由组合。
- `GET /api/projects` —— 已注册 `Project`（传 `?enabled=true` 过滤启用中的项目供新建会话选择器使用）。

## 3. 先建 WebSocket 订阅，再读 HTTP 账本

由于 `Nerves.events` 不为离线读者保留历史事件，务必**先建立 WebSocket 订阅，再发起 HTTP 账本拉取**。服务端会在完成 WebSocket 握手前先挂载订阅，从而消除两者之间的事件空窗：

### 单个 `Thread` 的实时流

1. 连接 `wss://<host>/api/trunkline/live?thread_id=<uuid>&replay=batch`（或传 `thread_key=<key>`；两者必须且只能传其一，否则服务端会以 WebSocket `1008` 关闭连接）。
   - `replay=batch` 会在实时事件前将进行中 `Run` 的快照打包为一个批次帧发送。
   - `replay=true` 逐条回放；`replay=false` 仅推送握手之后的新事件。
2. 握手成功后立即调用 `GET /api/trunkline/threads/{thread_id}`，读取持久化 `Run`、历史消息及待处理的 Deferred Action Batch。
3. 合并 HTTP 账本与实时流时按 `run_id` / `message_id` 去重。

### 全局 `Thread` 列表更新

1. 连接 `wss://<host>/api/trunkline/live/user` 订阅 `UserTopic(user.id)`（跨所有已绑定 `Channel` 的新建 `Thread`、标题变更与列表刷新；不提供回放）。
2. 握手完成后立即拉取 `GET /api/trunkline/threads` 初始化侧栏列表。
3. 如需跨会话的实时运行状态指示，可额外订阅 `wss://<host>/api/trunkline/live/activity`。

### 断线重连策略

当 WebSocket 因网络中断或消费过慢被服务端断开时，切勿假设未丢失增量。应重新以 `replay=batch` 建立连接，并再次请求 `GET /api/trunkline/threads/{thread_id}` 对齐持久化账本。

## 4. 发起对话、执行命令与中断任务

- **发送消息**：调用会话发消息接口时传入由客户端生成的稳定 `delivery_id`，保证网络重试时的幂等性。
- **发现与执行运行时命令**：
  1. 调用 `POST /api/commands/catalog`（传 `agent_id`、`address`，以及可选的 `conversation_id`、`refresh`、`prefix`）。界面仅展示标准 `CommandDescriptor` 字段（`name`、`description`、`argument_hint`、`unavailable_reason`）。
  2. 调用 `POST /api/commands/execute`（传 `command_id`、稳定的 `delivery_id` 与原始 `arguments`）。执行过程与输出通过 `/api/trunkline/live` 推送，HTTP 响应返回一个 `CommandOutcomeEvent` 用于追踪完成状态（若时间线已渲染实时事件，切勿再重复展示一次）。
- **协作式中断**：调用 `POST /api/trunkline/threads/{thread_id}/interrupt` 会返回 `202 Accepted`，并向目标 `AgentTentacle` 发送 `AsleepSignal`。客户端应等待 `/api/trunkline/live` 收到终止事件后再更新状态，而不要假定任务立即停止。

## 5. 处理审批、`Gateway` 调度与产物渲染

- **审批与提问**：根据 `Thread` 详情或实时 `DeferredActionBatch` 事件渲染卡片，每个批次仅提交一次响应；同时监听 `/api/trunkline/live` 的结果事件，以便用户在 Slack、Lark 或 Discord 响应后同步收敛 UI 状态。
- **`Gateway` 操作**：先通过 `GET /api/trunkline/threads/{thread_id}/operations` 获取当前 `Thread` 允许的操作，再按需触发 `POST /api/trunkline/threads/{thread_id}/teleport` 或 `POST /api/trunkline/threads/{thread_id}/summon`（返回 `202 Accepted`）。
- **远程文件与 `REH`**：通过 `Workspace` 文件树与 Diff 接口提供远程浏览和变更审查；重度编辑通过 `REH` 交由用户本机 IDE 处理，避免在客户端中重复构建完整编辑器。
- **产物与 `MCP Apps`**：所有 `HtmlArtifact` 与 `McpAppArtifact` 必须在严格沙箱化的独立 Origin `iframe` 中渲染，不得共享登录 Cookie。

## 6. 参考实现

仓库中的 `trunkline/src/` 是完整的 React 19 参考客户端，涵盖 WebSocket 状态同步、命令面板、审批卡片、远程文件浏览器、Diff 视图与沙箱化产物宿主。
