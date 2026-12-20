---
title: 术语表
description: Octomate 代码库与文档中所有核心领域术语与架构词汇的权威词典。
---

本页汇总 Octomate 的全部领域与架构术语。在站内各指南页面阅读时，悬停或聚焦任何带虚线下划线的术语均可直接呼出同一套词典的悬浮释义。

## 用户与领域术语

| 术语 | 含义 |
|---|---|
| `Octomate` | 核心服务协调器，管理所有已接入的 `Tentacle` 与共享领域 `Manager` |
| `Tentacle` | 由核心托管生命周期的集成单元，分为 `AgentTentacle`、`ChannelTentacle` 与 `McpTentacle` 三类 |
| `Inkling` | Octomate 内置的兜底 `AgentTentacle`，基于 `pydantic-ai-harness` 在服务端进程内运行，不依赖外部 CLI Harness（与同名开源模型无关） |
| `Native Session` | 你在本机 CLI、App 或 IDE 中直接运行的原生 Agent 会话，经 Hooks 与 `Tailer` 只读同步进 `Trunkline` 与 `History`，可随时 `Teleport` 到服务端 |
| `Driven Session` | 由 Octomate Server 响应 `Trunkline` 或聊天 Channel 消息主动启动和驱动的会话，运行在服务端隔离 `Habitat` 中并支持审批卡片与 `Steer` |
| `DM` | 与机器人的 1 对 1 私聊。默认 `dm_strategy: "continuous"`（Lark、Discord、NapCat、Trunkline 复用单一连续会话）；Slack 为 `"thread"` |
| `Group Chat` | 多人共享的群聊或频道，`@` 机器人时携带近期群聊摘要（`ChatRecapConfig`）开启独立任务 `Thread` |
| `Thread` | Octomate 的任务单元与持久化对话账本，归属于已注册用户，最多绑定一个主 `Project`（及可选附加项目） |
| `Conversation` | 一条 `Thread` 内某个 `AgentTentacle` 的模型消息流与外部运行时会话状态（`external_id`、Permission Mode、Effort） |
| `Habitat` | 面向单个用户的执行环境（`native`、`srt`、`sbx`），挂载 `Volume` 提供沙箱隔离并提供 `REH` 与 `SSH` 接入 |
| `Volume` | `.octomate/volumes/<owner_id>/` 下的持久化用户存储卷（`projects/`、`tree/`、`environments/`、`attachments/`、`profiles/<provider>/`） |
| `Profile` | 在 Habitat 中指按 Provider 物理隔离的凭据主目录（`profiles/<provider>/`，附带 `protected_paths`）；在账号中指绑定的 IM 平台身份 |
| `Project` | 归属单个用户的具名持久化 `Volume`，在 `Trunkline` 或经 `projects_create` / `projects_promote` 创建 |
| `Workspace` | 单次执行组合挂载的 `Volume` 集合（主 `Project` 或临时 `tree`、可选附加项目、`environments`、`attachments` 与用户 `Profile`） |
| `Worktree` | 可选的独立 Git Worktree（位于持久 `Project` Volume 内的 `.worktrees/<thread_id>`，需 Git 2.48+），用于隔离同项目并发 `Thread` |
| `REH` | 运行在 `Habitat` 内的 VSCodium Remote Extension Host（`1.143.17232+`），驱动 `Trunkline` 文件浏览、搜索、Git Diff 与受管命令 RPC |
| `Habitat SSH` | 经 WebSocket（`/api/threads/{thread}/workspace/ssh`）承载的 OAuth 鉴权 OpenSSH 隧道（`octomate login --ssh`），供终端或 IDE Remote-SSH 直连 |
| `Trunkline` | Octomate 原生 Web 工作台（统一时间线、审批、文件浏览器、全文搜索、Git Diff 与行内批注、Projects、Skills、Artifacts、设置） |
| `Gateway` | 跨 Agent 与跨 Channel 调度层（`inspect`、`summon`、`teleport`、`scheme`、`commission`、`whisper`、`send`） |
| `MCP Proxy` | 按用户隔离的统一上游 MCP 代理，支持独立 OAuth、持久化目录、排序 `mcp_search_tools` 与 MCP App 回调 |
| `Skill Pack` | 归属单个用户的标准 Agent Skills 快照包（`SKILL.md` + 附属文件），支持从 GitHub、Vercel `npx skills add`、ZIP 或文件安装并经 Octomate MCP 提供 |
| `Artifact` | 归属用户的持久化产物（`FileArtifact`、`HtmlArtifact` 或交互式 `McpAppArtifact`），支持通过 MCP 增删改查与元数据搜索 |
| `MCP App` | 由 MCP 工具返回（或从本地 Codex / Claude 运行中捕获）的交互式 HTML 界面，在沙箱视图中安全渲染 |

## 内部架构术语

| 术语 | 含义 |
|---|---|
| `AgentInk` | `AgentTentacle` 持有的上游 SDK / 协议传输层（与数据库和业务策略隔离） |
| `Chromo` | `ChannelTentacle` 的纯数据双向编解码器，在平台载荷与 `MessageEvent` / `MessageSegment` 间转换 |
| `ChannelInk` | `ChannelTentacle` 的平台 API 客户端（发消息、编辑、收发文件、开 DM、推荐/浏览/准备目标地址） |
| `Feeler` | `ChannelTentacle` 的渲染器集合（`timeline`、`markdown`、`segments`、`artifacts`、`approvals`、`ask_questions`、`oauth`、`status`） |
| `Siphon` | `ChannelTentacle` 的出站消费器，按 `Thread` 顺序消费 `Nerves.events` 并驱动 `Feelers` |
| `Nerve` | 单向事件总线：`Nerves.signals` 向 Agent 投递入站 `Signal`；`Nerves.events` 广播出站 `Impulse` |
| `Signal` | 发往 `AgentTentacle` 或活跃 `InvocationTopic` 的入站控制包（`DrivenAwakeSignal`、`NativeAwakeSignal`、`NudgeSignal`、`AsleepSignal`、`CommandSignal`、`DeferredActionBatchResponse`、`ContinueSignal`、`SummonSignal`、`GatewaySignal`） |
| `ThreadCursor` | 按 `Thread` 独立维护的一对消息游标（Agent 已受理的 `position` 与用户要求读取到的 `target`），支撑运行中 `Steer` 与自动衔接下一轮 |
| `Impulse` | 携带来源地址或主题（`ChannelTopic`、`ThreadTopic`、`UserTopic`）的单条出站事件 |
| `Kick` | 派发唤醒信号以启动或恢复一次 `Reflex` |
| `Sensing` | `AgentTentacle` 持续监听入站信号、转发实时审批响应与中断控制、并驱动 `Reflex` 的后台循环 |
| `Reflex` | 统一驱动式（`Awake`）与原生采集（`React`）轮次生命周期的 `pydantic-graph` 状态机 |
| `Invocation` | 绑定到一次 `Habitat`、`Workspace` 与协作式 `Interruption` 控制器的执行句柄 |
| `Tailer` | 服务端 Transcript 解码器，将本机 CLI WebSocket 流（`octomate <runtime> tail`）组装为持久化轮次且对本地日志只读 |
| `Route` | 渠道上可达的 `(agent, model)` 路由项，附带运行时发现的 `ModelMeta`（描述与支持的 `efforts`） |
| `Spill` | 存入 SQLite（`tool_output_spills`）的超长工具返回，提供内联预览与无损回读句柄（`read_tool_result`） |
| `Segment` | 强类型富文本消息段（文本、Markdown、提及、图片、文件、卡片、引用） |
| `Surface` | `Thread` 所在的宿主位置：自身（连续 DM / 平铺 Thread）或发起它的父级 Group Chat |
| `Client API` | HTTP + WebSocket 客户端接口（当前挂载于 `/api/trunkline/...`，正向通用多端 Client API 演进） |
