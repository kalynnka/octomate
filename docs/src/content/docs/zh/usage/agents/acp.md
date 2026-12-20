---
title: ACP
description: 通过 Agent Client Protocol 双向集成：对外暴露 Octomate Agent（type acp）或接入任意外部 ACP Harness（type acp_agent）。
---

:::note[持续演进中]
`ACP` 支持仍在完善中；入站 ACP 的客户端文件系统/终端回调与客户端自带 MCP Server 属于后续计划。
:::

Octomate 支持双向 `ACP`（Agent Client Protocol）接入：

1. **入站服务（`type: acp`）** — 通过统一的 ACP WebSocket 端点暴露 Octomate 已启用的全部 Agent，供外部 ACP Client 选择 Model、收发消息、处理审批并重新打开历史 Thread。
2. **出站接入（`type: acp_agent`）** — 将本机安装的任意 ACP 兼容 Harness 接入为 Octomate Agent，供 `Trunkline`、聊天 Channel 或入站 ACP 调用。

## 入站 ACP 服务（`type: acp`）

每个部署最多声明一次 `type: acp`：

```yaml
tentacles:
  acp:
    type: acp
```

1. 先启用并登录你希望暴露的 Agent Tentacle（`Claude Code`、`Codex`、`Inkling` 等）。
2. 通过 OAuth 获取 `acp` Scope 授权（如 `octomate login`），或在 `Trunkline` 的 **Account** 面板签发包含 `acp` Scope 的 API Key（见 [账号与 Token](/zh/get-started/operations/accounts/#客户端-oauth-授权)）。
3. 参照 [API 参考 → ACP](/zh/api/tentacles/acp/) 通过 WebSocket（远端使用 `WSS`）+ Bearer Token 建立连接；仅支持 stdio 的 ACP Client 需加一层传输桥接。

每个 ACP Session 对应一条可在 `Trunkline` 查看的 Octomate Thread，完整走 `Reflex` Graph 并推送实时 Checklist；断线会取消活跃任务并保留历史，重连支持 `load`（回放账本消息）或 `resume`（直接续接）。会话内切换 Model 或 Agent 会保留同一 Thread，同时各自隔离私有模型上下文。

## 出站接入外部 ACP Harness（`type: acp_agent`）

可按独立键名声明多个 `acp_agent`：

```yaml
tentacles:
  codex_acp:
    type: acp_agent
    provider:
      command: codex-acp
      args: []
      env:
        CODEX_CONFIG: '{"tools.update_plan.enabled":true}'
  trunkline:
    type: trunkline
    agents: [codex_acp]
```

启动时 Octomate 自动探测其 Model、推理档位与 Checklist 支持，并在受管 Workspace 中执行 Prompt；默认注入 Octomate HTTP MCP（若该 Harness 不支持 HTTP MCP，可设置 `gateway: false`）。

### 为 `acp_agent` 选择 Habitat

可通过 `habitat:` 指定已配置的 Habitat 名称。

:::caution[SRT 隔离依赖 Harness 主动委托工具执行]
搭配 `SRT` 时，ACP Harness 进程本身仍在宿主机运行，仅其委托给 Client 的文件与终端操作会落入 `SRT` 边界。由于协议无法校验 Harness 是否绕过委托直接使用内置工具，依赖 `SRT` 隔离前请先确认该 Harness 的工具委托行为；否则请改用 `native`（使用其自身沙箱）或 `sbx`（将 Harness 整体运行在 microVM 内）。
:::

## 当前限制

- 入站 ACP 暂不支持客户端侧文件/终端执行以及客户端自带 MCP Server。
- 暂未通过 ACP 广播媒体 Prompt 能力。
