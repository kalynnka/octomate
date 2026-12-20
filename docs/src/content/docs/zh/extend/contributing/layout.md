---
title: 仓库结构
description: Octomate Monorepo 目录总览：核心服务端、Tentacles、Habitats、Protocol、CLI、Trunkline 前端、Astro Starlight 文档站与测试套件。
---

Octomate 采用单一 Monorepo 结构，包含三个独立发版的 Python 包（`octomate`、`octomate-cli`、`octomate-protocol`）、`Trunkline` React 前端工作台与 Astro Starlight 双语文档站。

```text
octomate/
├── octomate/                核心服务端包（Python）
│   ├── base.py              Octomate 协调器与 FastAPI 应用入口
│   ├── app.py               应用工厂：加载配置并挂载各 Tentacle
│   ├── nerve.py             单向出站事件 Nerve 与入站信号 Nerve
│   ├── events.py            强类型出站事件定义
│   ├── signals.py           强类型入站控制与唤醒信号
│   ├── reflex/              Reflex 状态图：节点、状态与审批挂起器
│   ├── tentacles/           基类契约（agent、channel、mcp、feelers、hooks、
│   │                        tailer、acp）以及各平台/运行时具体实现
│   ├── habitat/             Habitat Provider（native、SRT、SBX）与 REH 桥接
│   ├── capabilities/        授予 Agent 的工具集：gateway、ask、todos、history、mcp
│   ├── managers/            持有 Arcanus 持久化与并发控制的领域 Manager
│   ├── schemas/             Arcanus Transmuter 与 Pydantic 领域模型
│   ├── types/               轻量公共类型（权限模式、JSON、枚举等）
│   ├── models/              SQLAlchemy ORM 表结构定义
│   ├── config/              Pydantic 配置模型与内置默认配置
│   ├── mcp/                 Octomate MCP 服务端与上游 MCP Proxy
│   ├── oauth/               Authorization Code / Device 授权流与 Token 存储
│   └── migrations/          Alembic 数据库迁移脚本
├── protocol/                octomate-protocol：服务端与 CLI 共享的线协议契约
├── cli/octomate_cli/        octomate-cli：运维命令行与本机 Hook / 流式客户端
├── trunkline/               React 19 + Vite 工作台与 Lonetrail 设计系统
├── docs/                    双语 Astro Starlight 文档站（EN + ZH）
│   ├── astro.config.mjs     5-Tab 侧栏结构、多语言配置与 Trunkline 样式桥接
│   ├── scripts/             静态 Griffe API 参考页生成器（generate_api.py）
│   └── src/                 Lonetrail 主题覆写组件与 content/docs/{en,zh}/ 正文
└── tests/                   单元测试、集成测试、测试桩与可选 trigger 真机校验
```

关于各目录之间的依赖方向与未来拆分规划，请参阅 [模块边界](/zh/concepts/architecture/boundaries/)。
