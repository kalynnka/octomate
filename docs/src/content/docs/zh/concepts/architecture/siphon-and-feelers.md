---
title: Siphon 与 Feelers
description: ChannelTentacle 如何解耦编解码（Chromo）、传输（Ink）、按线程保序消费（Siphon）、渲染层（Feelers）、流式管线与卡片回调机制。
---

每个 `ChannelTentacle` 将四类职责清晰拆分，确保平台差异被隔离在边界内，且任何渲染异常都不会拖垮 Agent 执行：

- **`Chromo`：** 纯编解码器，负责在平台原始载荷与核心 `MessageEvent` / `Segment` 之间双向翻译，不发送网络请求、不触碰数据库。
- **`ChannelInk`：** 平台传输层（发送、编辑、上传、下载、打开私聊、列举目标地址），不做内容策略与排版决策。
- **`Siphon`：** 订阅该 Channel 名下地址的 `Nerves.events`，并为每条 Thread 维护独立有序队列，避免某一条线程的慢接口阻塞其他线程。
- **`Feelers`：** 视图渲染层，决定实时运行流、回复消息、Artifact、交互卡片与 OAuth 链接在该平台如何呈现。

用 MVC 类比：**Model** 是运行事件流、Segment、账本与持久化 Action；**Feelers** 是 **View**；**Controller** 则是出站的 `Siphon` 与入站的 `ingest`。`Chromo` 仅承担编解码职责。

## 七大 Feeler

每个 Channel 默认自带可工作的纯文本实现，只需覆盖本平台支持富交互的部分（`Slack`、`Lark / Feishu` 与 `Discord` 几乎全部做了原生定制）：

| Feeler | 负责渲染 |
|---|---|
| `timeline` | 实时运行流（思考过程、工具调用、正文回复、Todo 清单、Subagent 与中途通知） |
| `markdown` | 非流式模式下的完整回复，按平台字数上限智能切块 |
| `segments` | 结构化片段回复（文本、提及、图片、文件、卡片、引用回复） |
| `artifacts` | 已持久化 Artifact 的标题、来源与需鉴权的预览链接 |
| `approvals` | 挂起工具审批的交互卡片 |
| `ask_questions` | 挂起批量提问的交互卡片 |
| `oauth` | 授权与 Profile 绑定链接 —— 基类强制私聊投递 |

:::note[`OAuthFeeler` 的私聊强制约束]
`OAuthFeeler.present` 实现在基类上，会自动解析调用者的私聊地址：即使请求来自共享群聊也会强制重定向到个人 DM，若平台无私聊能力则直接报错。各 Channel 子类只需实现 `send`，无权更改投递目的地。
:::

## `Siphon` 与先落库后渲染机制

`Reflex` Graph 从不直接调用任何 Channel 绘图。每个 Channel 在启动完成、开始接收入站消息前开启一条 `Siphon` 订阅，按事件类型分发给对应 Feeler：

- **流式通道（`stream.enabled: true`）：** `run_started` 到 `run_ended` 之间的全部事件交由 `timeline` 驱动。
- **非流式通道（`stream.enabled: false`）：** 运行途中的 `Send`、审批/提问卡片、Artifact 与 OAuth 链接即时渲染，最终正文回复在结束时一次性发出。
- **独立事件：** 移交通知、独立推送、Artifact、授权消息与失败提示各自进入专属 Feeler。

每条 Thread 在独立有序 Lane 中渲染。由于 `Reflex` 在发布事件**之前**就已把消息行写入 SQLite 并随事件携带行 ID，`Siphon` 在平台送出消息后会把平台消息 ID 回填到对应账本行。若平台接口临时报错，该 Lane 记录日志后继续处理后续事件，账本中的回复毫发无损。

`Trunkline` 的 Siphon 不做全局 Channel 订阅：每个浏览器 WebSocket 连接按需订阅当前正在查看的 Thread 与个人用户 Topic（包括源自 Slack、Lark、Discord 或 NapCat 的线程）。

## 共享流式管线（`feelers/output.py`）

流式渲染 Channel 复用六块基础机制：

1. **分块（`MarkdownChunker`）：** 在平台字数限制内（如 Discord 的 2000 字）按优先级寻找切分点：段落 → 换行 → 句子 → 空白。
2. **节流合批（`TextStreamBatcher`）：** 按 `stream` 配置缓存 Token 增量 —— 首片立即刷出，达到 `max_chars` 强制刷出，低于 `min_chars` 暂存，其余按 `flush_interval` 定时刷新。
3. **后台异步刷写（`StreamFlusher`）：** 每条流维护单个后台刷写任务，避免慢速平台编辑接口卡住事件消费循环；刷写期间到达的新增量自动合并。
4. **事件分发（`TimelineState.drive`）：** 单一 `match` 循环处理 `thinking_*`、`answer_*`、`tool_*`、`todo`、`message_sent`、`oauth_authorization`、`artifact_available`、`present_actions`。无论某个渲染钩子是否抛错都必须完整排空事件流；若最终文本未经过流式输出，则自动兜底补发一次。
5. **通知轮转（`begin_entry`）：** 渲染正文回复的钩子会标记当前消息位已出现正文；每当开启新条目（思考块、工具调用、Todo —— 不含工具返回结果）前先调用 `begin_entry`，若中间插入过正文通知则自动换新消息块，避免把中途文本揉进工具卡片内部。
6. **Subagent 子时间线：** Subagent 起止事件自动挂载嵌套子时间线展示。

内部路由与通信工具（`ask_questions`、`send`、`commission`、`whisper`、`teleport` 及输出工具）会被主动过滤，不渲染为噪音工具卡片。

## 交互卡片的回传设计

Suspender 持久化 Batch 并发布到运行流后，`Siphon` 按先审批、后提问的顺序渲染卡片，并把平台卡片消息 ID 记回对应 `DeferredAction` 行。`live` 与 `resume` 两类 Batch 在 Feeler 层展示完全一致，Feeler 不关心后端如何恢复。

针对不同平台限制，目前并存两种回调实现：

- **无状态按钮载荷（`Slack` 与 `Lark / Feishu`）：** 交互载荷直接携带 Batch ID、Action、分页与已填答复；点击回调校验载荷并在全部答完后构造一条 `DeferredActionBatchResponse`。
- **数据库加锁回查（`Discord`）：** 按钮 `custom_id` 仅携带 ID，点击时在按 Batch 加锁下回查 SQLite 状态（审批可跨重启存活，未提交的弹窗草稿不跨重启）。

两种实现都会拒绝重复提交已完结的 Batch；答复结果同样会向出站 Nerve 广播，使仍在展示卡片的 `Trunkline` 页面立即更新为已处理状态。

详见 [API 参考 → Feelers](/zh/api/tentacles/feelers/) 与 [Channel Feelers 与 Gateway](/zh/extend/deep-dives/channel-feelers-gateway/)。
