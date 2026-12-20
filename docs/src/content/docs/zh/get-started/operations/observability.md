---
title: 可观测性
description: 配置按 Tentacle 分色的日志输出、Logfire 追踪与各 Agent 原生 OTLP Telemetry 汇聚。
---

Octomate 的可观测性在 `config/observability.yaml` 中分三层配置：终端日志、核心链路 `Logfire` 追踪以及各 Agent 原生 Telemetry。

## 日志配置

```yaml
logging:
  level: INFO
  loggers:
    httpx: WARNING
```

每个 Tentacle 会自动认领对应厂商 SDK 的 Logger 并在控制台按品牌色高亮输出。在 macOS 上可通过 `octomate service logs --follow` 查看实时日志（CLI 维护操作记录在 `logs/server.log`）。运行中的服务端同时会在 `/docs` 暴露实时 FastAPI OpenAPI 文档。

## Logfire
```yaml
logfire:
  service_name: octomate
  environment: development
  send_to_logfire: false
  console: false
  scrub: true
  instrument:
    pydantic_ai: false
    httpx: false
    sqlalchemy: false
```

- `send_to_logfire: true` 在环境中存在 `LOGFIRE_TOKEN` 时自动上报 Span。
- `scrub: true` 会脱敏会话地址及用户/聊天/消息 ID，同时保留 Channel 与 Run 标签。
- 开启追踪后核心链路（Kick、Reflex Node、Channel Ingest、Habitat/Workspace 操作与 Agent Run）自动产出 Span；`instrument` 下的三个开关用于按需开启高流量底层库诊断。

## Agent 原生 Telemetry

在对应 Agent Tentacle 配置块中开启 `instrument: true`，即可将 Agent 内部执行链路挂接到触发它的同一个 Trace 下：

| Agent | 配置项 | 行为 |
|---|---|---|
| `Claude Code` | `tentacles.<id>.instrument` | 导出 CLI 原生 OTLP Span 并透传父 Trace 上下文 |
| `Codex` | `tentacles.<id>.instrument` | 导出 App-Server 原生 OTLP Span，并在请求中注入 W3C Trace Parent |
| `DeepSeek Harness` | `tentacles.<id>.instrument` | 将 Session 事件记录为当前 Kick 下的结构化日志 |
| `Inkling` | `logfire.instrument.pydantic_ai` | 复用 Pydantic AI 内置 Instrumentation 并自动继承当前 Span |

本机运行的 Native Session 不受以上开关影响。完整配置字段见 [API 参考 → Observability](/zh/api/config/observability/)。
