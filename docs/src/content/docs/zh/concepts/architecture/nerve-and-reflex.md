---
title: Nerve 与 Reflex
description: Octomate 两条单向 Nerve 与 pydantic-graph Reflex 状态机如何协调 Driven Turn、Native 采集、运行中 Steer、命令执行、挂起审批与跨端移交。
---

Octomate 用两条严格单向的 **Nerve**（`octomate/nerve.py`）和一套带类型的 **`pydantic-graph` Reflex 状态机**（`octomate/reflex/`），把「消息传输」与「任务执行」彻底解耦。每条 Reflex 都由承接执行的 `AgentTentacle` 持有并驱动。

## 两条单向 Nerve

- **`Nerves.signals`（入站信号通道）：** 将 `Signal` 信封（`DrivenAwakeSignal`、`NativeAwakeSignal`、`CommandSignal`、`GatewaySignal`、`SummonSignal`、`ContinueSignal`、`DeferredActionBatchResponse`、`NudgeSignal`、`AsleepSignal`）从 Core、Channel 或 HTTP API 送达目标 `AgentTentacle` 或活跃 `InvocationTopic`。
- **`Nerves.events`（出站事件流）：** 将活跃 Run 与 Native `Tailer` 产生的 `Impulse` 事件广播给订阅该 Channel、Thread 或用户 Topic 的监听者。

**三条硬不变量：**
1. 两条 Nerve 均不走「请求-响应」往返 —— Agent 处理完信号后产生的结果只会写入数据库账本并发布到 `Nerves.events`。
2. 不为缺席的读取者缓存历史 —— 晚加入的客户端（如在 `Trunkline` 打开进行中的 Thread）先读持久账本，再无缝接上实时流。
3. 发布方对订阅方一无所知，且绝不通过 Nerve 驱动任何 Channel —— 各 Channel 通过各自的 `Siphon` 订阅 `Nerves.events`。

## Driven Turn 与 Native Turn

- **Driven Turn（服务端驱动）：** 入站消息、命令或 Gateway 指令经 `Nerves.signals` 唤醒目标 Agent Tentacle，由 `Awake` 解析上下文、`Route` 选定 Agent 与 Model、`React` 在 `Habitat` 内启动执行。
- **Native Turn（本机同步采集）：** 本地 CLI / IDE 发起的会话经 Provider `Tailer` 解码上传。实时进行中的 Turn 会以 `NativeAwakeSignal` + 实时事件流进入 `sense`，校验归属后直接进入 `React` 进行旁路观察，不会额外启动进程或准备工作区；历史补录或离线上传仅落库，不唤醒线程。

两条路径共用同一套活跃 Reflex 注册表，并向 `Nerves.events` 发布一致的事件结构，因此 `Trunkline` 可以统一实时展示 Driven 与 Native 会话。

## Reflex 状态图

每个节点的 `run` 返回类型注解即声明了它允许跳转的后继节点，图构建器直接从类型注解推导状态迁移：

```mermaid
flowchart TD
    Producer(["Signal 生产方"]) --> Signals["Nerves.signals"]
    Signals --> Sensing["AgentTentacle Sensing"]
    Upload(["Native Transcript 上传"]) --> Tailer["Provider Tailer"]
    Tailer -->|历史回放| Replay["仅记录历史，不唤醒"]
    Tailer -->|实时 Turn| Sensing

    Sensing -->|Driven 入口| Awake
    Sensing -->|Native 实时流| React
    Sensing -->|实时 Batch 响应| Live["直达等待中的请求"]
    Sensing -->|AsleepSignal| Interrupt["触发协作中断"]

    Awake -->|运行中线程跟进| Nudge["推进 ThreadCursor 并发送 NudgeSignal"]
    Nudge -.->|InvocationTopic| React
    Awake -->|普通消息 / ACP| Route
    Awake -->|显式 Slash Command| Command
    Awake -->|恢复挂起 Batch| ResumeDeferred
    Awake -->|Native Scheme| Scheme
    Awake -->|Thread Summon| Summon
    Awake -->|独立并行 Summon| React
    Awake -->|Thread Teleport| Teleport

    Route --> React
    React -->|游标仍有未读跟进| React
    React -->|交由其他 Agent| Signals
    React -->|summon| Summon
    React -->|scheme| Scheme
    React -->|teleport| Teleport
    React -->|挂起等待人工| Deferred(["End: Suspended"])
    React -->|完成| Done(["End: Done"])

    Command -->|直接反馈 / 执行完毕| Done
    Command -->|summon / scheme / teleport| Summon
    Command -->|挂起等待人工| Deferred

    Summon --> React
    Scheme --> React
    Teleport -->|绑定项目或继续执行| React
    Teleport -->|落地新线程等待发言| Done
    ResumeDeferred -->|仍未答完| Deferred
    ResumeDeferred -->|带入答复结果| React
```

## 各节点职责

- **`Awake`** —— 一次性解析入站信号写入 `ReflexState` 并执行准入策略：
  - 将普通消息与 ACP 交给 `Route`，显式 Slash Command 交给 `Command`，已答复的 `resume` 模式 Batch 交给 `ResumeDeferred`，原生 `Scheme` 交给 `Scheme`，线程操作直达 `Summon` / `Teleport`；独立并行 `Summon` 会在 `Awake` 创建独立账本与可选 `Project` 后直达 `React`，原线程不受影响。
  - 若目标线程**已在运行中**，后续补充消息（`DrivenAwakeSignal`）不会开启第二条 Reflex，而是推进 `ThreadCursor.target` 并向运行中的 Invocation 发送 `NudgeSignal`。
- **`Route`** —— 确定性选出 `(agent, model)`，不引入额外分流 LLM：优先调用方显式指定 → 已被 Handoff 锁定的 Agent → Channel 默认 Agent。群聊主界面永不锁定归属，防止一次对话劫持全群后续消息。
- **`React`** —— 消费单轮 Turn 的事件流（Driven 或 Native 实时流）：
  - Driven 路径中，准备用户的 `Habitat`、能力集与 Gateway Session；收到 `RunReadyEvent`（或结果）后推进 `ThreadCursor.position`，同时在 `InvocationTopic` 挂起 Steer 监听；若选中了其他 Agent，则通过 `Nerves.signals` 续传。
  - Native 路径中，在发布完成事件前先提交 Run 与消息绑定；若进行中的本地 Turn 通过 MCP 发起 `Scheme` 或 `Teleport`，Reflex 可在上传继续的同时立即处理并返回工具结果。
  - Driven 轮次正常结束后，检查 `ThreadCursor.position` 与 `target` 之间是否仍有未读跟进消息；若有则自动循环进入下一轮 `React`。
- **`Command`** —— 直接执行显式运行时命令，绕过 `Route` 与常规聊天 Prompt 拼接。在 Command Manager 的回合锁保护下校验 `delivery_id` 幂等性，在调用运行时前先提交 `ThreadCommand` 回执（重试绝不重复执行），随后直接返回反馈（`CommandResult` / `CommandError`）或复用同一 Invocation 消费命令触发的模型流。命令回执保留在历史中，但不参与待读聊天消息且不推进 `ThreadCursor`。
- **`Summon`** —— 携带简报把当前 Thread 主导权移交给目标 Agent 并重新进入 `React`（原地移交与并行独立线程均由 `React` 写入追加式 Handoff 记录）。
- **`Scheme`** —— 在目标 Channel 打开调用者的私聊（DM），解析负责该 DM 的 Agent（或回落为该 Channel 默认 Agent），携带提炼简报重入 `React`。
- **`Teleport`** —— 在校验通过的目标地址创建新 Thread，分叉对话消息，沿用原 Thread 的 `Project` 与工作区快照（或为无项目线程原地绑定指定 Project），迁移 Agent Session，并在需要续跑或附带提示词时重入 `React`。Native Teleport 在创建或通告落点前会先完成全量 Transcript 校验。
- **`ResumeDeferred`** —— 从持久化 `resume` 模式 Batch 重建上下文，经由 Conversation 反查线程、恢复用户 Profile 与能力集，将人工答复作为工具结果带回 `React`。

## 运行中 Steer 与 `ThreadCursor`

每条 Thread 在 `thread_cursors` 表维护一对读游标：

- **`position`：** 运行中 Agent 已受理的最后一条消息 ID。
- **`target`：** 用户要求 Agent 读取到的最后一条消息 ID（闭区间）。

当线程运行期间收到补充消息时：
1. `Awake.admit()` 推进 `ThreadCursor.target`，等待当前 Invocation 就绪（`RunReadyEvent`）或休眠，然后向 `InvocationTopic(invocation.id)` 发送 `NudgeSignal`。
2. `React.steer()` 读取 `position` 到 `target` 之间的待读消息，将附件同步进 Habitat，并调用 `await agent.steer(invocation, prompt)`：
   - 若运行时支持中途注入（目前为 `Codex` 的 `turn.steer`），`position` 立即推进到被吸收的消息。
   - 若运行时返回 `False`（`Claude Code`、`Inkling`、`DeepSeek`、`ACP`），`position` 保持不变，待当前 Turn 正常结束后 `React` 自动消费所有未读补充开启下一轮。

## 只发布，不渲染

Reflex Graph 不直接操作任何 IM 或 UI，且严格坚持**先落库、后发布**：

- `reflex_awake` 与 `reflex_asleep` 始终成对包裹整次 Kick（`finally` 保证休眠事件必发）。
- `run_started` 与 `run_ended` 包裹单次 Agent Run（一次 Kick 可包含多次 Run，如 `Summon` 接力或 `Teleport` 续跑）。
- 每条回复、迁移提示与跨端推送都先写入账本再带上行 ID 发布到 `Nerves.events`，供 Channel `Siphon` 渲染后回填平台消息 ID；渲染失败绝不会拖垮 Agent 执行。
- 事件同时扇出到**执行所在 Thread**与**Kick 发起源 Thread**，使 `Trunkline` 能全程追踪跨线程流转；而私密内容（私聊 `Send` 与 OAuth 授权链接）**仅**发布到目标私聊地址。

## 挂起恢复、内部小图与中断

- **`live` 与 `resume` 两种 Batch：** 触发审批或提问时，Suspender 将 Batch 持久化并随运行流广播。子进程 Harness（`Claude Code`、`Codex`、`DeepSeek`、`ACP`）在内存中原地等待（`live` 模式），Sensing 把 `DeferredActionBatchResponse` 直接交回等待点，Server 重启后点击旧卡片会明确报错而不会误启新任务；`Inkling` 则把图状态挂起落库（`resume` 模式），重启后依然可通过 `ResumeDeferred` 恢复。
- **`Inkling` 内部小图：** 单轮 Turn 内，`Inkling` 运行一套子图（启动/恢复 → 执行模型 → 消解挂起项），会先按当前权限策略（`dontAsk` / `bypassPermissions`）在进程内自动消解，仅把真正需要人工拍板的项交给 Suspender。
- **`AsleepSignal`（协作中断）：** 不新增图节点，直接送达活跃 Invocation 共享的 `Interruption` 控制器（即使在 Harness 尚未启动完时收到也会记住）；对 Native Turn 仅停止旁路观察，不会杀掉本机进程。
- **单进程并发控制：** 每条 Thread 同一时刻只允许一个活跃 Reflex，由进程内 `active_reflexes` 注册表守卫 —— 这也是当前部署保持每库单实例的核心原因。

接口细节见 [API 参考 → Nerve & Events](/zh/api/nerve/) 与 [API 参考 → Reflex Graph](/zh/api/reflex/)。
