---
title: Gateway
description: 通过 Teleport 把本地进行中的任务异步转移到 Server 接力，用 Summon 切换或并行拉起 Agent，用 Scheme 转入私聊，用 Commission 后台委派，用 Send 跨端推送结果。
---

`Gateway` 是连接本地 Agent、Octomate Server 与各聊天 Channel 的统一路由层。你无需死记工具名 —— 直接用自然语言说出意图，或在 `Trunkline` 中通过 `/` 命令面板与顶部操作按钮触发，Agent 就会调用对应的 `Octomate MCP` 工具完成调度。

> 帮我看看现在可以把这段对话转到哪些 Channel，每个地方有哪些可用的 Agent？

## Teleport

**`Teleport`**（`gateway_teleport`）把一段私密对话 —— **包括本机正在进行的 `Claude Code` 或 `Codex` 会话** —— 连同完整对话历史、Model、推理档位（Effort）、权限模式与 Project Workspace 快照一并迁移到 Server 或其他已连接的 Channel。

> 把这个会话 Teleport 到我的 Slack 私聊，接着从第 3 步往下做。

### 本地任务异步转交 Server 接力

在笔记本本地用 `Claude Code` 或 `Codex` 开好头，随时通过 `Teleport` 把它转到 `Trunkline`、`Slack`、`Lark / Feishu` 或 `Discord` 私有子线程，让任务在 Server 的隔离 `Habitat` 中继续异步执行 —— 即使合上电脑也不中断，本地原会话仍保持完整可用。

- **原生会话自动识别：** `Codex` 每次 MCP 调用都会携带当前线程 ID；`Claude Code` 则由 `octomate claude hooks install` 注册的 `PreToolUse` Hook 自动注入会话标识。
- **迁移前完整校验：** Native Teleport 在创建或通告目标线程前，会先校验 Transcript 归属权、最近一轮已完整上传的 Turn、权限模式、目标路由是否支持原 Model 以及导入元数据。历史缺失或模型不匹配时会直接拒绝，不会留下空线程。
- **同运行时要求：** 目标 Channel 必须挂载同一运行时的 Agent Tentacle，由第一条兼容路由承接历史并在 Server 驱动会话中继续执行。

### 审批、续跑与各 Channel 落点规则

- **工具审批：** 由 Agent 发起的 `Teleport` 先经过对应 Harness 的常规工具审批，通过后再由 Gateway 校验目标地址（审批被拒则不发生迁移；地址被拒会退回给 Agent 修正）。你在 `Trunkline` 界面主动点击的 Teleport 本身就是明确指令，不再重复弹窗；如果会把私密对话发往共享群聊，界面会先给出提示。
- **落地后立即续跑或等待：** Agent 调用时可决定落地后是否立刻继续执行；从 `Trunkline` 触发时默认在新线程等待你的下一条消息（若同时填写了提示词则会立即执行）。
- **各平台落点行为：**
  - **`Trunkline`：** 总是新建一条独立私密 Thread（即使源对话本身也在 `Trunkline`）。
  - **`Slack` 与 `Lark / Feishu`：** 在你的绑定私聊（DM）或你与机器人共同所在的频道/群聊下新开子线程。已有子线程内不能再嵌套子线程。
  - **`Discord`：** 支持校验成员与建帖权限后的文字频道与论坛频道（`chat_type="group"`、`chat_id` 为频道 ID）。私密来源落地为私有子线程；论坛帖子始终公开（返回地址会标明 `shared`）。Discord DM 不支持独立子线程。
  - **`NapCat`：** 无子线程概念，`Inspect` 会标注 `metadata.barred`，`Teleport` 会直接拒绝。
- **隐私边界：** 只有私密会话（本地 Native 会话、`Trunkline` Thread、Slack DM 子线程、Lark 一对一私聊、Discord 私有子线程）允许跨端 `Teleport`。群聊中的任务请改用 [Scheme](#scheme) 携带摘要转入私聊。

### 携带或原地绑定 `Project`

- **携带已有 Project：** 从已绑定 Project 的 Thread 发起 `Teleport`，目标 Thread 会保留同一个 Project，并获得独立的工作区快照（包含未提交修改与 `.env` 等被忽略文件），源工作区不受影响。Teleport 不会切换 Project。
- **临时对话挂载 Project：** 对尚未绑定 Project 的 Thread，可直接让 Agent 在动手改文件前挂载指定 Project —— Workspace 就绪后 Agent 会自动继续任务：

> 把这个任务绑定到 website 这个 Project，继续排查失败的测试。

- **支持的 Agent：** 服务端驱动的 `Claude Code`、`Codex`、`Inkling`，以及本地 Native `Claude Code` 与 `Codex` 会话（基于最近一轮完整上传的 Turn）。`DeepSeek Harness` 暂不支持 Teleport。

## Summon

**`Summon`**（`gateway_summon`）根据一份结构化简报（目标、背景、关键决策与下一步）拉入另一个 Agent 协作。Summon **不会**复制本机未上传文件，也不会迁移正在运行的操作系统进程。

### 原地移交（不指定目标地址）

把当前 Thread 的主导权交给同一 Channel 上配置的另一个 Agent：

> 把这个任务移交给 Codex 来实现，把我们刚才敲定的方案带过去，让它在提交前先给我看 Diff。

- 接手的 Agent 会负责后续所有跟进回复。
- 群聊主界面与本地 Native 会话不支持原地移交。

### 并行开启独立线程（指定目标地址）

指定目标地址后，系统会在目标位置打开一条独立可见的新 Thread，由新 Agent 按简报推进，同时你当前的对话继续保持原 Agent 和历史 —— 服务端会话与本地 Native 会话均支持：

> 在 Trunkline 里单独拉起一条线程让 Codex 去查 website 项目的失败测试，把复现步骤带给它，我们这边继续讨论方案。

- 可选绑定已注册的 `Project`（在 Worktree 模式下可同时指定起始分支）。
- 调用会立即返回新线程地址而不阻塞等待结果，后续直接在对应新线程内跟进即可。
- 每次调用都会开启一条新任务，切勿重复调用 `Summon` 来查询进度。

## Scheme

**`Scheme`**（`gateway_scheme`）将群聊中的讨论提炼为一份简报并转入你的私聊（DM），避免泄露整段群聊上下文。

> 敏感的部署参数细节我们转到我的私聊里继续聊。

- 目标可设为 `{"kind": "dm"}`（当前 Channel 的私聊）或 `{"kind": "dm", "channel": "discord"}`（跨端转入另一个已绑定 Channel 的私聊）。
- 转入当前 Channel 私聊要求来源为共享群聊；跨端转入其他 Channel 的绑定私聊同样支持从私密会话发起。
- 需要先完成 Profile 绑定（`oauth_link_profile` 或在 `Trunkline → Profile` 绑定）且目标平台支持私聊。

## Commission 与 Whisper（Inkling 专属）

使用 `Inkling` 时可把自包含子任务交给其他 Agent 后台处理：

> 请让 Codex 评审一下这份设计文档，然后把它的结论和你的观点做个对比。

- **`Commission`**（`gateway_commission`）：向其他可用 Agent 委派后台任务并回收结果，`Inkling` 始终作为你的主联系人。
- **`Whisper`**（`gateway_whisper`）：向正在执行委派任务的 Agent 补充后续指令。
- **非交互约束：** 后台委派任务无法中途停下向你请求审批或提问，未预授权的操作会被直接拒绝。请提供充足上下文并限定在当前权限可执行范围内；若需要人工交互，请改用 [Summon](#summon)。

## Send、Inspect 与 Dismiss

- **`Send`**（`gateway_send`）：向当前对话（`{"kind": "here"}`）或绑定私聊（`{"kind": "dm", "channel": "..."}`）推送进度、总结或文件，不转移当前对话：

  > 把这份发布摘要私聊发到我的 Slack，然后这边继续处理下一项。

  尚未绑定服务端 Thread 的本地 Native 会话必须显式指明目标 `channel`。
- **`Inspect`**（`gateway_inspect`）：只读发现工具（在 `Codex` 等支持只读注解的 Harness 上可免审批直接执行）：
  - `reveal="routes"`：列出当前可达的 `(agent, model)` 组合。
  - `reveal="destinations"`：按层级逐级浏览目标 Channel 地址（带 `metadata.inside` 表示可继续展开下级目录；带 `metadata.barred` 说明为何不可在此新建线程）。
- **`Dismiss`**：在保存最终状态后释放已完成的 Workspace，同时完整保留对话历史。仅用于任务收尾，日常暂停无需调用（详见 [Projects & Workspaces](/zh/usage/workflows/workspaces/)）。

## 从本地原生会话调用 Gateway

接入 [Octomate MCP](/zh/usage/workflows/octomate-mcp/) 后，你在本机终端或 IDE 里运行的 `Claude Code`、`Codex` 可直接 `Inspect` 路由、把自己 `Teleport` 到 Server、在任意已连 Channel 中 `Summon` 并行线程，或用 `Send` 把结果发到私聊。注意本地未同步的磁盘文件不会自动随 `Summon` 传到服务端；若目标 Agent 需要操作远端文件，请绑定对应的服务端 `Project`。
