---
title: Agent Tentacle Protocol
description: AgentTentacle 与 AgentInk 的规范契约、13 项能力核对清单以及标准能力矩阵模板。
---

本文定义所有 `AgentTentacle` 必须遵守的规范协议。阅读前请先熟悉 [Tentacle Principles](/zh/concepts/protocols/principles/)；最小可运行骨架见 [开发 Agent Tentacle](/zh/extend/guides/agent-tentacle/)。

## 核心分层（`AgentInk`、`AgentTentacle`、`AgentSiphon` 与 Traits）

- **`AgentInk`（`octomate.tentacles.agent.AgentInk`）** — 封装上游 SDK/协议 I/O、客户端生命周期（`__aenter__`/`__aexit__`）、参数预设、原始事件流、原生命令 RPC 以及外部 Session 复制与迁移；严禁导入 Manager、审批策略或 Channel 代码。
- **`AgentTentacle[AgentOutputT, AgentDepsT: AgentDeps]`（`octomate.tentacles.agent.AgentTentacle`）** — 提供与 `pydantic-ai` 一致的具象门面（`run()`、`run_stream_events()`、`subagent_run()`）、生命周期模板（围绕 `prepare()`/`teardown()` 的 `__aenter__`/`__aexit__`）、权限持久化以及命令钩子，并通过不可变的 `deps: AgentDepsT`（来自 `octomate.managers`）持有宿主机 Manager。
- **`AgentSiphon`（`octomate.tentacles.agent.AgentSiphon`）** — 与 Channel 侧 `Siphon` 对称：订阅 `Nerves.signals`、管理活跃 `Reflex` 任务并路由 `AsleepSignal` 与实时审批响应，将 `AgentTentacle` 与 Reflex Graph 解耦。
- **可选组合 Trait（`octomate.tentacles.agent.traits`）** — 按运行时能力按需组合，避免基类膨胀：
  - `DrivingTrait`：实时审批/提问 `pendings`、`await_human()`、观察者脱离保护 `observe_run()`、`driving()` 会话排重以及 `relocate_session()`。
  - `NativeTrait`：`hook_router`、`transcript_router`、`observing()`、`authorize_native_session()` 以及共用的 WebSocket `stream_session()` → `stream_attached()` 握手流程。
  - `TranscriptTrait`：`read_fork_transcript()` 与 `fork_transcript()`，用于将已上传的原生历史导入驱动会话。

### 核心方法与钩子契约

| 方法 | 归属 | 契约要求 |
|---|---|---|
| `discover_models()` | `AgentTentacle` | 在 `prepare()` 阶段（Channel 启动前）调用 `self.deps.providers.register_models(self.id, catalog)` 注册 Route |
| `stream_turn(user_prompt=None, *, output_type=None, **options)` | `AgentTentacle` | 抽象单轮流式钩子，接收 `Unpack[RunOptions[AgentDepsT]]`，返回 `ReactEventStream`（按序产出核心 `StreamEvents` 并以 `AgentRunResultEvent` 结束）；基类具象 `run()` 与 `run_stream_events()` 统一委托于此 |
| `prepare()` / `teardown()` | `AgentTentacle` | *（可选）* 由基类 `__aenter__` / `__aexit__` 模板在 `AgentInk` 与 `AgentSiphon` 之间按序调用的启停钩子 |
| `apply_permission_mode(conversation, mode)` | `AgentTentacle` | *（可选）* 当底层运行时支持时，由 `set_permission_mode(...)` 落盘后下发给活跃会话 |
| `steer(invocation, prompt)` | `AgentTentacle` | *（可选）* 将运行中跟进提示词注入当前活跃 Invocation 并返回 `True`；默认返回 `False`，由 `Reflex` 通过 `ThreadCursor` 自动在下一轮执行 |
| `fork_session` / `relocate_session` | `AgentInk` | 独立复制或迁移外部 Session；若上游不支持则诚实声明 `supports_session_fork = False` |

## 13 项 Agent 能力核对清单

每个面向生产使用的 `AgentTentacle` 都应逐项对照以下 13 个维度 —— 完整实现或诚实声明不可用：

| # | 维度 | 核心不变量 |
|---|---|---|
| 1 | **注册与配置** | 在 `octomate/config/tentacles.py` 添加判别式 `AgentConfig` 变体（通过 `singleton` 声明实例 ID 是否固定等于 `type`），在 `octomate/app.py` 懒加载导入并传入 `deps=octomate.managers` |
| 2 | **生命周期与 `AgentInk`** | 实现 `AgentInk.__aenter__` / `__aexit__` 及可选 `prepare()` / `teardown()` 钩子，由 `AgentTentacle.__aenter__` / `__aexit__` 统一编排 `ink`、`prepare()`、`AgentSiphon` 与逆序排空 |
| 3 | **Habitats 与 Volumes** | 通过 `invocation.habitat` 启动子进程，在 Habitat 内解析路径，不假设 Core 宿主机磁盘直达 |
| 4 | **Sessions 与 Fork** | 首轮前持久化原生 Session ID；支持独立 `fork_session` + `relocate_session` 或在 `AgentInk` 上显式设置 `supports_session_fork = False` |
| 5 | **事件流与内容** | 实现 `stream_turn(...)` 产出强类型 `StreamEvents`（文本增量、思考、工具调用与结果、Todo、Artifact 及最终 `AgentRunResultEvent`） |
| 6 | **MCP 与凭据隔离** | Driven Run 隔离本机 Hook/插件/MCP；按调用者身份挂载 Octomate MCP；真实凭据不写入 `shared/home/` |
| 7 | **审批与权限** | 通过 `DrivingTrait.await_human` 与强类型 Action Batch 桥接审批与提问；`interactive=False` 时拒绝需人工干预的操作 |
| 8 | **协作式中断与 Steer** | 响应 `invocation.interruption` 触发原生取消并在退出前完成流收尾与落库；若运行时支持中途注入，可选覆写 `steer(invocation, prompt)` |
| 9 | **模型发现与元数据** | 以 `<provider>:<model>` 命名 Route，通过 `self.deps.providers.register_models(self.id, catalog)` 上报运行时 `ModelMeta`（描述与支持的原生 `efforts`） |
| 10 | **命令与 Skills** | 使用强类型 `CommandDescriptor` 实现 `probe_commands` 与 `execute_command`，绝不将未识别斜杠命令当作普通聊天发送 |
| 11 | **Native 采集与 Tailer** | 组合 `NativeTrait`（支持历史导入时同时组合 `TranscriptTrait`）；Hook 与 WebSocket 路由受 `hook_guard`（`hooks` Scope）保护；记录 `ExternalAgentRun` 字节偏移与 Turn ID 避免重复入库 |
| 12 | **Compaction 与 Subagent** | 运行时压缩上下文不删改 Octomate 可见账本；Subagent 通过 `subagent_run` 映射为独立子 Conversation |
| 13 | **持久化与可观测性** | 所有写库走 `self.deps` Manager；认领厂商 Logger（`log_names`）、设置 `brand_color`，开启 `instrument` 时传播 Trace 上下文 |

## 能力矩阵模板

在 `Usage → Agents` 中为每个新 Agent 诚实填写以下能力表：

| 能力项 | 支持情况（`Yes` / `Partial` / `No`） | 说明 |
|---|---|---|
| Driven 流式文本、思考与运行中 `Steer` | | 实时中途注入或经 `ThreadCursor` 自动接续下一轮 |
| 交互式审批与提问 | | 进程内 `live` 或跨重启持久化 `resume` |
| Habitats（`native` / `SRT` / `SBX`） | | 凭据隔离模型 |
| 独立会话 Fork（`Teleport` / `/fork`） | | |
| 运行时命令与 Skills | | |
| Native Hooks、Tailer 与 Turn 去重 | | |
| Subagent 与任务清单（Checklist） | | |
| Artifacts / HTML 可视化 / MCP Apps | | |

深入说明：[Agent Commands & Skills](/zh/extend/deep-dives/agent-commands/)、[Native Hooks & Tailers](/zh/extend/deep-dives/native-ingest/)、[Sessions, Compaction & Subagents](/zh/extend/deep-dives/agent-sessions/)。API：[API 参考 → Base Contracts](/zh/api/tentacles/base/)。
