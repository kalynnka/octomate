---
title: 系统总览
description: Octomate 核心协调器、单向 Nerve、Reflex 状态机、Tentacles、Habitats 与本地 Tailer 的整体架构。
---

Octomate 是一个**自托管的 Agent 协作中枢与远端执行协调层**：一侧连接你常用的 Agent（`Claude Code`、`Codex`、`DeepSeek Harness`、`ACP` 及内置 `Inkling`），另一侧对接 `Trunkline` 与各聊天 Channel（`Slack`、`Lark / Feishu`、`Discord`、`NapCat`）；中间由统一的持久化账本、`Reflex` 状态机、`MCP Proxy` 与隔离 `Habitat` Workspace 串联起来。

## 系统拓扑

```mermaid
flowchart TD
    Chat["Channels (Slack · Lark · Discord · NapCat)"] --> ChannelT["ChannelTentacle (Chromo · Ink · Siphon · Feelers)"]
    Web["Trunkline 与外部 Clients"] --> ClientAPI["HTTP + WebSocket Client API"]
    Local["本地 Native Agents (Claude · Codex · DSH)"] --> Hooks["Hook 路由 + Transcript Tailers"]

    ChannelT --> Signals["Nerves.signals (入站)"]
    ClientAPI --> Signals
    Hooks --> Tailer["Native Tailer"]

    Signals --> AgentT["AgentTentacle (Sensing · Reflex Graph)"]
    Tailer --> AgentT

    AgentT --> Managers["Core Managers (Arcanus + SQLite WAL)"]
    AgentT --> Habitat["Habitat (native · SRT · SBX) + Volumes + REH"]
    AgentT --> MCP["Octomate MCP 与 MCP Proxy"]

    AgentT --> Events["Nerves.events (出站)"]
    Tailer --> Events

    Events --> ChannelT
    Events --> ClientAPI
```

## 核心组件

- **`Octomate`（`octomate/base.py`）** — 统一持有所有 `Manager` 与已注册 `Tentacle`。启动时按顺序完成项目对账、Workspace Fork 能力探测、挂载 `MCP` 传输层，然后并发进入所有 Agent 与 MCP Connector（确保模型目录就绪），最后进入各 Channel（每个 Tentacle 设 30 秒启动预算）。关闭时按逆序先退出 Channel，避免消息流入正在关闭的会话。
- **Managers（`octomate/managers/`）** — 唯一接触数据库的层级，通过 `Arcanus` Transmuter 操作启用外键约束的 SQLite WAL 数据库。
- **两条单向 `Nerve`（`octomate/nerve.py`）** — `Nerves.signals` 负责将入站指令投递给目标 Agent；`Nerves.events` 向订阅中的 Channel 与控制台广播出站 `Impulse`。Nerve 上不做请求-应答，晚到的读者先读账本再订阅实时流。
- **`Reflex`（`octomate/reflex/`）** — 基于 `pydantic-graph` 的强类型状态机，由目标 `AgentTentacle` 执行每一轮 Turn、显式命令、审批恢复与 `Gateway` 流转。
- **`Habitat` 与 `Volume`（`octomate/habitat/`）** — 隔离 Agent 运行环境（`native`、`SRT`、`SBX`），将敏感 `profiles/` 与 `shared/home/` 分离，并通过 `REH` 支持人用本地 IDE 直接接入同一 Workspace。
- **`Siphon` 与 `Feelers`（`octomate/tentacles/siphon.py`、`feelers/`）** — 按 Thread 保序消费出站事件，将其渲染为各平台原生卡片与流式输出。

继续阅读：[模块边界](/zh/concepts/architecture/boundaries/)、[Nerve & Reflex](/zh/concepts/architecture/nerve-and-reflex/) 与 [Habitats & Volumes](/zh/concepts/architecture/habitats-and-volumes/)。
