---
title: 模块边界
description: 单向依赖规则、厂商 SDK 懒加载、当前代码结构以及规划中的同级模块化演进方向。
---

Octomate 在线协议契约、核心领域逻辑、具体 Tentacle 实现与应用传输层之间坚持严格的**单向依赖**。

## 依赖方向

```mermaid
flowchart BT
    Protocol["octomate_protocol (Wire Contracts)"]
    Core["octomate (Core · Managers · Nerve · Reflex · Base Contracts)"]
    Tentacles["Concrete Tentacles (Agents · Channels · MCP)"]
    App["App 装配与传输层 (REST · WebSocket · 规划中的 Local RPC)"]
    Web["Trunkline Web UI"]
    CLI["octomate_cli"]

    Core --> Protocol
    Tentacles --> Core
    App --> Core
    App --> Tentacles
    CLI --> Protocol
    Web -.->|HTTP + WS| App
    CLI -.->|HTTP + WS| App
```

- **Tentacle 直接依赖 Core。** 具体实现直接导入 `AgentTentacle`、`ChannelTentacle`、Manager 与 Pydantic Schema，不额外引入冗余 SDK 封装或重复 Schema。
- **Core 绝不反向依赖具体 Tentacle。** 核心 Manager、`Reflex` 与 Auth 只依赖基类契约和显式声明的能力属性（如 `surfaces`、`thread_strategy`、`supports_session_fork`），不写 `isinstance(..., ConcreteTentacle)` 分支。
- **Tentacle 之间互不导入。** 各厂商实现相互隔离，并在装配阶段懒加载对应 SDK，避免未启用的 Tentacle 占用启动内存（按需加载 `lark_oapi`、`claude_agent_sdk`、`openai_codex` 等重型依赖可显著降低常驻内存）。

## 当前布局与规划演进

| 维度 | 当前实现 | 规划演进（*Planned*） |
|---|---|---|
| Core 与具体 Tentacle | 同在 `octomate/` 下（`octomate/tentacles/<vendor>/`），由构造器懒加载 | 拆分为同级 Python 包（`octomate`、`octomate_tentacles`、`octomate_app`），仍以单 Wheel 统一发布 |
| `Octomate` 宿主类 | 在 `octomate/base.py` 中继承 `FastAPI` | 退回纯领域协调器，由 `octomate_app` 装配并挂载至 REST/WebSocket（及可选本地 RPC）传输层 |
| `Trunkline` 后端 | 位于 `octomate/tentacles/trunkline/`（`/api/trunkline/...`） | 抽象为通用 Client API，供 `Trunkline` Web、规划中的 `Electron` 桌面端、CLI 及第三方客户端共用 |
| 共享 Workspace 包 | `protocol/`（`octomate_protocol`）与 `cli/`（`octomate_cli`）已独立为 `uv` Workspace 包 | 保持不变，确保 CLI 轻量化且不依赖服务端运行时 |

新增代码请严格遵循上述单向依赖规则，确保后续模块化拆分仅涉及机械迁移。延伸阅读：[Tentacle Principles](/zh/concepts/protocols/principles/)。
