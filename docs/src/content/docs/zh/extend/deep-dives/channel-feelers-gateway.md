---
title: Channel Feelers & Gateway
description: 定制流式时间线、审批/提问/OAuth/产物 Feelers、Gateway 目标地址发现与校验，以及 UserTopic 会话列表通知。
---

当 `ChannelTentacle` 跑通基础消息收发后，有两层扩展能让它真正贴合目标平台的原生体验：**`Feelers`**（决定运行流、审批与产物如何渲染）和 **`Gateway` 地址钩子**（决定 `Thread` 如何迁入或迁出该平台）。

## 1. 定制 `Feelers`

在 `Tentacle` 的 `__init__` 调用 `super().__init__(...)` 之后替换 `self.feelers`，只覆写平台能原生渲染的部分，其余保留默认实现即可。

### 流式时间线（`TimelineState` 与 `TimelineFeeler`）

继承 `TimelineState`，仅覆写平台支持绘制的钩子：

| 钩子 | 用途 |
|---|---|
| `answer_delta` | 通过编辑消息或平台流式接口增量输出回复文本 |
| `tool_start` / `tool_end` | 渲染实时工具调用状态卡片或折叠摘要 |
| `todo` | 更新任务清单 |
| `answer_segment` | 发送原生媒体附件（图片、文件等） |
| `actions_presented` | 刷出缓冲区文本，或提示当前正在等待用户输入 |

实现时间线时需遵守三条核心不变量：

1. **遵守 `noticed` 与 `begin_entry` 约定**：任何渲染了回复正文的钩子都必须置位 `noticed`；任何准备开启新视觉条目的钩子必须先调用 `begin_entry()`，确保前一段流式输出干净收尾。
2. **将平台 I/O 与驱动循环解耦**：使用 `TextStreamBatcher`（读取 `config.stream`）与 `StreamFlusher` 控制编辑频率，避免慢速平台 HTTP 请求阻塞 `Nerves.events` 消费。
3. **在 `actions_presented` 期间保持界面存活**：待处理的审批或提问可能只是暂停执行而非结束轮次，应保持思考与回答区域处于打开状态。`actions_presented` 与流事件、清理阶段严格串行执行。

在 `TimelineFeeler.open` 中申请平台渲染载体，并在退出时记录最终消息 ID。

### 审批、提问、OAuth 与产物

- **`ApprovalFeeler` 与 `QuestionFeeler`**：覆写 `present` 发出交互卡片并返回每个 Action 的平台消息 ID。处理按钮回调时：
  - 按平台能力决定在按钮回调中内嵌紧凑的类型化状态（Slack、Lark），还是只带 ID 并从 SQLite 重建（Discord）。
  - 拒绝已不再处于 pending 状态的批次点击。
  - 构造 `DeferredActionBatchResponse`，**仅当整批所有 Action 全部完成作答后**，再通过 `Nerves.signals` 派发给归属的 `AgentTentacle`。
- **`OAuthFeeler`**：继承并实现 `send`；基类已负责私聊路由校验，确保 OAuth 链接不会落进共享群聊。
- **`ArtifactFeeler`**：可沿用默认纯文本摘要，或继承实现 `send` 绘制原生链接卡片。所有权校验与投递记录仍留在基类。
- **`Feelers.present`**：只负责展示收到的图报告事件，绝不在 Feeler 内构造新事件。仅在需要自定义 `Gateway` 迁移提示或错误展示样式时覆写。

## 2. `ChannelInk` 上的 `Gateway` 地址钩子

`Gateway` 全程直接使用 `ChannelAddress`，不引入额外的 target 或 landing 包装对象。仅用于界面展示的信息放入 `ChannelAddress.metadata`（`name`、`inside`、`barred` 为通用键；平台特有字段如 `server` 可通过继承 `AddressMetadata` 的 `TypedDict` 挂载在自定义 `ChannelAddress` 子类上）。`metadata` 不参与相等性与哈希计算。

| 钩子 | 职责 |
|---|---|
| `ChannelInk.suggest_addresses(address, source_address)` | 可选的候选目标发现，返回请求者可能迁往的地址，不得创建会话或发消息。`Gateway` 会按 Session 缓存推荐；实际执行不依赖预先发现。 |
| `ChannelInk.list_addresses(address, inside)` | 逐层浏览目标位置（`inside=None` 列出顶层容器如服务器，后续传入上层条目的 `metadata["inside"]`）。只列出已绑定用户可见的地方；不可落脚处用 `metadata["barred"]` 说明原因，而非静默隐藏。 |
| `ChannelInk.prepare_address(address, source_address)` | 校验父容器类型、请求者与机器人权限以及共享可见性，返回经平台验证的 `ChannelAddress`，不支持则直接拒绝且不建线程。`ChannelTentacle.prepare_address` 会先检查渠道归属并禁止嵌套后再委托给 Ink。 |
| `ChannelTentacle.start_thread(address, hint)` | 在准备好的地址上创建全新 `Thread` 并返回最终地址。默认实现会在 DM `chat_id` 为空时先通过 Ink 解析，再调用一次 `start_sub_thread`。失败时直接拒绝，绝不悄悄复用已有 `Conversation`。 |

`Gateway` 会通过 `thread_user_id(profile)` 核对目标地址与请求者已绑定身份是否一致（`Trunkline` 直接使用注册的 Octomate 身份）。

## 3. `UserTopic` 与 `Thread` 列表通知

读者可订阅 `ChannelTopic`、`ThreadTopic` 或已注册用户的 `UserTopic`：

- 发布方负责判定可见权限，并分别向每位有权接收的用户 `UserTopic` 发布通知。
- `ThreadManager.publish` **仅在数据库事务提交后**才发出 `Thread` 列表变更事件。
- 继承来的历史记录不会自动授予实时通知权限；工作子线程与列表接口一致，不进入 `Thread` 列表通知。

延伸阅读：[Siphon & Feelers](/zh/concepts/architecture/siphon-and-feelers/)、[API Reference: Feelers](/zh/api/tentacles/feelers/) 与 [API Reference: Nerve & Events](/zh/api/nerve/)。
