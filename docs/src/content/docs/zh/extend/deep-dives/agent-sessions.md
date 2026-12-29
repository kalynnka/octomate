---
title: Sessions, Compaction & Subagents
description: 管理 Agent Session 生命周期：AsleepSignal 协作式中断、AgentInk 分叉与迁移、上下文压缩与子 Agent 会话隔离。
---

除跑通单轮对话之外，生产级 `AgentTentacle` 还必须妥善处理四件事：不损坏 `Session` 的协作式中断、`Gateway` 调度时的跨 `Habitat` 分叉与迁移、运行时上下文压缩，以及子 `Agent` 会话隔离。

## 1. 协作式中断（`AsleepSignal` 与 `Interruption`）

由于 `AgentSiphon.sensing` 独立于 `Reflex` 任务持续运行，即使任务正在执行中，`AgentSiphon.sense` 仍能即时收到 `AsleepSignal`（按 `ThreadKey` 或 `invocation_id` 寻址）：

- **通过 `InvocationManager`（`self.deps.invocations`）获取调用上下文**：经由 `WorkspaceManager.acquire` 组合当前轮次的 `Workspace`（`Volume` 与 `Habitat`），并注册调用的 `Interruption` 控制器。
- **协作式响应 `Interruption`**：把运行时的原生停止钩子（例如 SDK 取消/中断调用或协作式取消令牌）挂载到 `Interruption` 上，使 `await control.request()` 能平滑终止远端执行。
- **退出前落盘终态**：用户触发中断后，仍应继续收集并落盘当前轮次的终态记录（`record_agent_run`），再向上报告 `RunInterrupted`，保证同一条 `Conversation` 下一轮可无缝续跑。
- **区分服务关闭与用户中断**：`AgentTentacle.__aexit__` 会先退出 `AgentSiphon`（置位 `self.closing = True` 并取消、排空活跃 `Reflex` 任务），再等待脱离观察者的 `DrivingTrait.run_tasks`、调用 `teardown()`、退出 `self.ink`、取消剩余 `DrivingTrait.pendings` 并失效命令缓存，确保正在排空的 `Reflex` 在 SDK 客户端关闭前完成收尾。

### 观察者提前脱离（`DrivingTrait.observe_run`）

如果底层 Harness 在调用方停止读取事件流后仍需短暂完成终态通知或状态写入，组合 `DrivingTrait` 并用 `self.observe_run(events)` 包装事件生成器；`AgentTentacle.__aexit__` 会在关闭阶段自动等待 `self.run_tasks`，使外层的 `Gateway` 与 `Habitat` 资源保持存活直到收集器退出。

## 2. Session 分叉与迁移（`AgentInk`）

外部运行时的 Session 操作统一放在 `AgentInk` 子类中，方便 `Gateway`、`Teleport`、`Summon` 等共享调用方直接调用，同时不掺杂 `Conversation` 持久化逻辑：

| 方法 / 标记 | 行为约定 |
|---|---|
| `supports_session_fork: ClassVar[bool] = True` | 若运行时无法创建相互独立的历史分支，设为 `False`（如 `AcpInk` 与 `DeepseekInk`）。 |
| `fork_session(session_id, *, cwd, habitat, home=None, env=None) -> str \| None` | 在目标 `habitat` 内创建**独立**的运行时 Session 副本并返回新的外部 Session ID。后续在分支上的操作绝不能污染源 Session。 |
| `relocate_session(session_id, *, cwd, habitat) -> None` | 当 `Workspace` 路径变更时迁移按目录索引的会话数据；使用全局 Session ID 的运行时保持默认空实现即可。 |

当历史完全由 Octomate 存储在 SQLite 中时（例如 `Inkling`），直接使用 `AgentInk()` 即可 —— `fork_session` 返回 `None`，由 Octomate 直接复制账本行。

### 宿主机路径与 `Habitat` 内路径

当目标运行在 `Habitat` 中时，切勿从 Core 直接读写宿主机文件系统来拷贝 Session 文件。务必通过目标 `habitat` 提供的 `REH` 或存储接口落盘，确保 `SRT` 与 `SBX` 行为一致。

## 3. 运行时上下文压缩（Compaction）

原生 Harness（`Claude Code`、`Codex`、`DeepSeek`）会在上下文接近窗口上限时自动压缩内部对话记忆：

- **Octomate 账本保持只增不减**：运行时压缩仅缩减 Harness 侧发给模型的上下文，绝不删除 SQLite 中的持久化 `Conversation` 历史。用户在 `Trunkline` 与 `History` 检索中始终能看到完整记录。
- **及时更新 `external_id`**：若压缩或分叉生成了新的上游 Session ID，务必在当前轮次结束前通过 `ConversationManager` 持久化新的 `external_id`。
- **避免重复回灌**：不要把 SQLite 中的全量历史再次喂给已经靠 `external_id` 自行维护上下文的外部 Harness。

## 4. 子 `Agent` 执行（`subagent_run`）

当运行时在单轮内派生子 `Agent`（例如 `Claude Code` 或 `Inkling` 的子任务工具调用）：

- 通过 `ConversationManager.ensure(..., subagent_id=..., parent_conversation_id=conversation.id)` 创建或获取子 `Conversation`。
- 子 `Agent` 的轮次写入子 `Conversation`，确保父时间线流式输出、Token 统计以及 Transcript 上传（`/hooks/<agent_id>/transcripts/{conversation_id}/offsets`）彼此隔离。
- 子 `Agent` 的 `Conversation` **绝不能**作为命令执行目标（`CommandManager.validate` 会显式拒绝）。

参考接口定义：[API Reference: Base Contracts](/zh/api/tentacles/base/) 与 [API Reference: Habitat Managers](/zh/api/habitats/managers/)。
