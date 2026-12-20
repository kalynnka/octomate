---
title: Claude Code
description: 通过 Claude Agent SDK 在 native、SRT 或 SBX Habitat 中运行 Claude Code，并采集或 Teleport 本地 Session。
---

`type: claude` 通过 Claude Agent SDK 驱动服务端 `Claude Code` 任务，并通过 Hooks 与 Transcript 流采集本机 Session。

## 配置与启用

先以服务端账号完成一次 `Claude Code` 登录，再写入 `config/tentacles.yaml`：

```yaml
tentacles:
  claude:
    type: claude
    habitat: native               # 或 srt / sbx
    permission_mode: default      # 原样透传给 SDK 的权限级别
    max_turns: ~
    approval_timeout: 3600
    instrument: false
```

启动时 Octomate 会向 SDK 内置 CLI 查询 Model 目录与 Provider，并按 `<provider>:<model>`（例如 `anthropic:claude-opus-5-5`）注册 Route。本地会话采集与 MCP 配置见 [接入本地 Agent](/zh/get-started/clients/)。完整字段见 [API 参考 → Agents Config](/zh/api/config/agents/)。

## Driven Run 与 Habitat

- Driven Run 会启用 Claude 原生任务/待办工具（在支持的 Channel 上展示实时 Checklist），并进程内挂载 Octomate MCP 工具（`mcp__octomate__<tool>`）。
- 在 `SRT` 与 `SBX` Habitat 中，Claude 运行在隔离边界内并使用受管 `Profile` 与 `Project Volume`，任务结束后由 Octomate 从 Habitat 拉取 Transcript。
- 非托管 Habitat 下，命令运行在 Claude 原生 Sandbox 内（拒绝无 Sandbox 重试），文件工具严格受限于主 `Project Volume` 与附加的 `additional_projects`。
- 本机 `Claude Code` 会话中触发的原生 `MCP Apps` 也会自动捕获并在 `Trunkline` 中回放。
- 每个 Conversation 同一时间仅串行运行一个 Turn；运行中途从 `Trunkline` 或任意聊天 Channel 发送的补充消息会挂入 `ThreadCursor`，待当前 Turn 正常结束后自动衔接执行下一轮。当 Thread 绑定项目时，Octomate 会先将 Claude Session 迁移至目标 Workspace 槽位再继续恢复。

:::caution[SRT 中的 Claude 订阅凭据边界]
在 `SRT` 中，Claude Code Harness 与其 Shell 子命令共享同一个 Sandbox 边界。Octomate 已通过原生 `Read`/`Edit` 拒绝规则保护 `profiles/claude/.credentials.json`，但被批准执行的任意 Shell 命令仍可能读取该文件。请谨慎审查 Shell 命令审批；若要求凭据彻底脱离 Agent 命令边界，请选用带宿主凭据库的 `SBX`（不会挂载 `profiles/` Volume）。详见 [Habitats & Volumes](/zh/concepts/architecture/habitats-and-volumes/)。
:::

## 运行时命令

Octomate 以安全模式读取宿主机 CLI 的内置命令目录（不发 Prompt、不创建会话）。即使目录探测为空，Octomate 自带的 `/plan` 与 `/fork` 依然可用：

| 命令 | 处理方式 |
|---|---|
| `/context`、`/compact`、`/clear` | 原生 SDK 执行；直接文本反馈记入 Command Receipt，不虚构模型 Run。`/clear` 保留 Octomate 历史并切换至 Claude 新 Session ID。 |
| `/plan [on\|off]` | Octomate 控制项，保存 `plan` 或 `default` 权限模式供后续 Turn 使用。 |
| `/fork` | 复制历史、配置与 Workspace 创建独立 Thread 与 Claude Session（不自动触发 Turn）。 |
| `/model`、`/effort`、`/permissions`、`/resume` | 禁用原生斜杠命令 —— 请使用 Octomate 选择器、`/effort` 或会话权限控制。 |
| `/goal` | 不暴露。 |
| 其余上报命令与 Skills | 原样透传参数给原生执行；触发模型执行的命令走标准流式输出与审批记录。 |

## 审批与提问

- **工具权限：** 超出当前权限模式的工具调用会暂停并推送审批卡片；选择“本会话允许”会持久化在当前 Conversation 上。
- **提问：** 拦截 `AskUserQuestion` 并渲染为交互卡片（最多 5 个选项，支持单选/多选）。
- 由于 SDK 客户端在进程内挂起等待，待回答的审批/提问不跨服务端重启持久化（重启后发送新消息仍可继续该 Session）。
- `gateway_teleport` 遵循 Claude 自身的 MCP 权限策略，不额外叠加二次确认。

## Native Session 与 Teleport

运行 `octomate claude hooks install` 后，本机提示词、Subagent 对话、会话标题与原始 Transcript 字节会实时上传，任意本机会话均可随时通过 [Teleport](/zh/usage/workflows/gateway/#teleport) 将截至最近已完成 Turn 的历史迁移到 Server 继续运行。独立的 `PreToolUse` Hook 会为自发 Teleport 注入当前 Session ID。在本地恢复 Driven Session 时，若运行时身份匹配会自动跳过已落库的 Driven Turn。

## 当前限制

- **远程 `ssh` 配置块**目前仅解析并打印告警，尚未执行远端调度。
- **结构化输出**仅校验一次，不含自动重试循环。
- **Driven Prompt 中的图片**暂不支持（当前仅传文本）。
