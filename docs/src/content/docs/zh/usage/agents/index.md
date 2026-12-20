---
title: Agents
description: 对比 Octomate 内置 Agent Tentacle，配置 Habitat 与 Route，以及了解模型元数据与任务清单。
---

所有 `AgentTentacle` 实现同一套 Octomate 契约 —— 驱动轮次执行、流式输出进展、桥接审批与提问、上报模型目录 —— 同时完整保留各 Harness 原生的运行时能力与登录态。

## 内置 Agents

| Agent | `type` | 运行时 | 支持的 Habitat | 本地会话采集与 Teleport | 典型场景 |
|---|---|---|---|---|---|
| [Claude Code](/zh/usage/agents/claude-code/) | `claude` | Claude Agent SDK 子进程 | `native`、`srt`、`sbx` | 支持（`hooks` + `tail` + `Teleport`） | 完整 Claude Code 工作流、SRT/SBX 隔离、子 Agent |
| [Codex](/zh/usage/agents/codex/) | `codex` | 共享 `openai-codex` app-server | `native`、`srt`、`sbx` | 支持（`hooks` + `tail` + `Teleport`） | Codex 工作流、Skills、HTML 可视化与 MCP Apps |
| [DeepSeek Harness](/zh/usage/agents/deepseek/) | `deepseek` | 托管 `dsh web` 子进程（*实验性*） | `native`、`sbx` | 支持（经 Claude 方言 Bridge） | 本地与远端试用 DeepSeek Harness |
| [ACP](/zh/usage/agents/acp/) | `acp` / `acp_agent` | Agent Client Protocol（*WIP*） | `native`、`sbx` | 服务端驱动会话 | 通过 ACP 暴露 Octomate 或接入外部 ACP Harness |
| [Inkling](/zh/usage/agents/inkling/) | `inkling` | 进程内 `Pydantic AI` | `native`、`srt`、`sbx` | 不支持（仅服务端运行） | 通用协调助手、`commission`/`whisper`、重启持久审批 |

## 最小配置

在 `config/tentacles.yaml` 的 `tentacles:` 下声明各 Agent，并将其 ID 加入对应 `Channel` 的 `agents:` 列表：

```yaml
tentacles:
  claude:
    type: claude
    habitat: native            # 或 config/octomate.yaml 中声明的 srt / sbx
    permission_mode: default
  codex:
    type: codex
    habitat: native
    permission_mode: user_review
  inkling:
    type: inkling
    models:
      - name: anthropic:claude-sonnet-5
```

所有 Agent 共用字段：

- `enabled`（默认 `true`）—— 启停控制，无需删除配置。
- `gateway`（默认 `true`）—— 设为 `false` 可在服务端驱动轮次中关闭 Gateway 调度工具。
- `habitat`（默认 `native`）—— 指定 `config/octomate.yaml` 中的命名 Habitat；共用同一 Habitat 名称的 Agent 共享该用户的运行时实例。
- `protected_paths` —— 相对于用户 Home 的凭据保护路径列表。

原生 CLI 运行时（`claude`、`codex`、`deepseek`）必须使用与 `type` 同名的 Tentacle ID 且全服唯一；`acp_agent` 可用不同键名声明多个实例。

## Route 与运行时模型元数据

**Route** 是渠道上可达的一组 `(agent, model)` 路由项，附带运行时自动发现的 **`ModelMeta`**（能力描述与支持的推理 `efforts` 档位）。

- `Claude Code`、`Codex`、`DeepSeek Harness` 与 `ACP` 启动时直接从运行时自动发现模型目录与 `ModelMeta`。
- `Inkling` 读取 `tentacles.yaml` 中配置的 `models:` 列表，首项为默认路由。
- 每个渠道可访问所有已绑定 Agent 的全部模型，排在 `agents:` 首位的 Agent 默认响应新对话。

## 任务清单（Checklists）

可要求任意支持的 Agent 以任务清单追踪多步骤进度：`Inkling` 内置持久化会话 Todo 能力；`Claude Code`、`Codex`、`DeepSeek Harness` 与 `ACP` 输出原生任务清单事件并在支持的 [Channels](/zh/usage/channels/) 上实时渲染。

继续阅读 [Permission Modes](/zh/usage/workflows/permissions/) 与 [Sessions](/zh/usage/workflows/sessions/)。
