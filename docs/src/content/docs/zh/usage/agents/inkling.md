---
title: Inkling
description: Octomate 内置的 Pydantic AI Agent：支持跨重启持久化审批、commission/whisper 多 Agent 编排、待办管理与大输出 Spill。
---

`Inkling` 是 Octomate 进程内自带的 [Pydantic AI](https://ai.pydantic.dev/) Agent，无需外部 CLI 即可接入任意 Pydantic AI 支持的 Model，适合作为日常通用助手与多 Agent 协作调度中枢。

## 配置与 Provider

在 `tentacles.inkling.models` 中至少声明一个 Model（首项为默认 Route）：

```yaml
tentacles:
  inkling:
    type: inkling
    habitat: native                 # 或 srt / sbx
    models:
      - name: anthropic:claude-sonnet-5
      - name: anthropic:claude-opus-5
        settings:
          thinking: high
    permission_mode: default        # default | dontAsk | bypassPermissions
    request_limit: 256
    naming_model:                   # 可选；默认复用当前 Turn 的 Model
      name: anthropic:claude-haiku-4-5
```

在 `config/providers.yaml` 中配置 Provider 凭据（留空时自动回退到 `ANTHROPIC_API_KEY` 等原生环境变量）：

```yaml
providers:
  anthropic:
    api_key: sk-ant-...
  openai:
    base_url: https://api.openai.com/v1
  vertex:
    project: my-gcp-project
    location: global
  bedrock:
    region_name: us-east-1
```

支持的 Provider 前缀：`openai`、`openai-chat`、`deepseek`、`google`、`google-cloud`、`anthropic`、`bedrock`。Anthropic、Bedrock 与 OpenAI 默认开启 Prompt Caching。完整字段见 [API 参考 → Providers & Models](/zh/api/config/providers/)。

## 内置能力

- **富文本回复：** 流式文本输出，支持按各 Channel 能力渲染引用、@提及与媒体内容。
- **`ask_questions`：** 批量结构化提问并渲染为交互卡片。
- **历史检索与 MCP Proxy：** 检索用户跨 Channel 历史并直接调用其已授权的 [MCP Proxy](/zh/usage/workflows/mcp-proxy/) 工具。
- **Gateway 编排：** 除 `summon`、`teleport`、`scheme`、`send` 外，额外内置 `commission`（委派后台 Agent 执行并回报结果）与 `whisper`（向被委派 Agent 追问跟进），详见 [Gateway](/zh/usage/workflows/gateway/)。
- **会话待办：** 已绑定账号的对话可使用 `todos` 工具维护多轮任务清单。
- **项目 Workspace 工具：** 当 Thread 绑定[项目](/zh/usage/workflows/workspaces/)时，自动获得受审批保护的文件、Shell 与仓库工具（进程环境变量中的 Provider API Key 会对 Shell 隐藏）；未绑定项目时不挂载任何文件系统工具。
- **自动会话命名：** 与回复并行异步更新会话及 Thread 标题（可单独指定 `naming_model`）。

## 持久化审批与权限策略

与在内存中挂起子进程的外部 Harness 不同，`Inkling` 的审批和提问通过 `Reflex` Graph 持久化 —— **待处理的审批与提问可跨服务端重启保留**：

- `default` — 所有审批与提问均推送给用户决定。
- `dontAsk` — 自行决定提问、拒绝审批并在回复中说明假设。
- `bypassPermissions` — 自动放行审批并自行回答提问。

`Teleport` 同样受 `requires_approval` 约束（`default` 询问、`bypassPermissions` 放行、`dontAsk` 拒绝）。

## 超大工具输出 Spill 与摘要

当工具返回值过大时，在进入模型上下文前自动做 Spill 或摘要压缩：

```yaml
tentacles:
  inkling:
    tool_output:
      enabled: true
      over_tokens: false
      retention_hours: 6
      bands:
        - over: 10000
          action: {kind: spill, preview_chars: 1000}
        - over: 100000
          action: {kind: summarize}
```

默认超过 10,000 字符触发 Spill（完整落盘，向模型返回 1,000 字符预览与按需读取句柄）；超过 100,000 字符由当前模型自动摘要。
