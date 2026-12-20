---
title: Codex
description: 通过共享 openai-codex App-Server 驱动 Codex，支持运行时命令与 Skills、HTML 可视化、MCP Apps 与本地会话 Teleport。
---

`type: codex` 为每个 Tentacle 启动一个共享的 `openai-codex` App-Server 进程驱动服务端任务，并通过 Hooks 与 Rollout 流采集本机 Codex 会话。

## 配置与启用

先以服务端账号完成一次 `Codex` 登录，再写入 `config/tentacles.yaml`：

```yaml
tentacles:
  codex:
    type: codex
    permission_mode: user_review   # user_review | auto_review | full_access
    approval_timeout: 3600
    effort: ~                      # none | minimal | low | medium | high | xhigh | max | ultra
    summary: ~                     # auto | concise | detailed | none
    personality: ~                 # none | friendly | pragmatic
    runtime:
      # codex_bin: /opt/bin/codex
      config_overrides: []
```

启动时 App-Server 会上报全部可用 Model 及推理档位，按 `<provider>:<model>`（默认 `openai`）注册 Route。除非设置 `runtime.codex_bin`，否则使用的是 SDK 内置二进制。本地客户端接入见 [接入本地 Agent](/zh/get-started/clients/)，完整字段见 [API 参考 → Agents Config](/zh/api/config/agents/)。

## Driven Run

- 单个共享 App-Server 统一承担模型发现、Skills 发现与全部 Driven 对话，默认开启 `update_plan` 展示任务清单，并在每轮结束后同步 Codex 生成的标题。
- **原生运行中 Steer（`turn.steer`）：** 当 Codex 正在执行 Turn 时，从 `Trunkline` 或任意已接入的聊天 Channel 发送补充消息，提示词会直接注入当前运行中的 Turn，无需中断重来。
- `user_review` 与 `auto_review` 下启用 Codex 原生 `workspace_write` Sandbox，`full_access` 关闭 Sandbox 与审批弹窗。修改权限模式会立即同步至已加载 Thread 并在下一轮生效。
- Driven Run 会屏蔽本机 Hooks、插件、Apps 与本地 MCP 配置，改为注入受控的 `octomate_driven` HTTP MCP（`mcp__octomate_driven`），使用按用户隔离的临时 Token 并在用户切换或过期时自动轮换。

## 运行时命令与 Skills

| 命令 | 可用条件 | 说明 |
|---|---|---|
| `/approve [review-id]` | 自动审查拒绝后可用 | 批准上一轮被自动拒绝的操作并重新发起受记录执行 |
| `/compact` | 已有 Codex Session 时可用 | 压缩 Codex 上下文，同时保留 Octomate 可见历史 |
| `/plan [on\|off]` | 已有 Codex Session 时可用 | 切换 Codex 规划模式供后续 Turn 使用 |
| `/review [branch]` | 已有对话时可用 | 对工作区未提交变更或目标分支运行 Codex 内置 Review |
| `/init` | 已有对话时可用 | 让 Codex 在 Workspace 中生成或更新 `AGENTS.md` |
| `/status` | 随时可用 | 显示对话配置、最近 Token 用量与 ChatGPT 账号额度（不触发 Turn） |
| `/mcp` | 已有 Codex Session 时可用 | 列出当前对话的 MCP Server、工具数与认证状态 |
| `/reasoning [level]` | 已有对话时可用 | 保存推理强度（与 `/effort` 共用校验） |
| `/fork` | 完成至少一轮 Driven Run 后可用 | 复制历史、配置与 Workspace 快照创建独立 Thread（不自动触发 Turn） |
| `/model`、`/project`、`/task`、`/worktree` | Trunkline 快捷控制 | 打开对应选择器或新编辑器，不立即启动 Run |
| `/local`、`/fast`、`/memories`、`/personality`、`/cloud`、`/ide-context`、`/feedback`、`/pet`、`/side` | 已禁用 | 客户端专属或尚未集成的能力 |
| `/goal` | 不暴露 | 暂缓集成 |

当对话拥有 Workspace 后，已启用的 Skills 会与命令一并出现在命令面板中，并走标准流式与审批链路执行。

## HTML 可视化与 MCP Apps

Driven 与 Native Codex 会话均可产出独立的交互式 HTML 可视化产物（Native 采集需在本机用户级 CLI 配置 `~/.config/octomate/config.toml` 的 `[attachments]` 中开启 `upload_html_snapshots = true`），在 `Trunkline` 中直接内联展示（其他 IM Channel 展示卡片或链接），并在 Run 结束后继续对所属用户可读；Driven 与 Native Codex 运行中的原生 `MCP Apps` 也会自动捕获并持久化供 `Trunkline` 回放。详见 [Artifacts](/zh/usage/workflows/artifacts/) 与 [API 参考 → Artifacts Config](/zh/api/config/artifacts/)。

## 审批与提问

命令执行审批、文件修改审批、MCP 工具授权与 Elicitation 都会按原生 Thread ID 异步路由为交互卡片（某个会话等待审批不会阻塞其他会话）。`auto_review` 与 `full_access` 下由 Codex 内部处理。挂起中的等待状态位于内存中，不跨重启持久化。`gateway_teleport` 默认遵循 Codex 的 `prompt` 审批模式。

## Native Session 与 Teleport

运行 `octomate codex hooks install` 注册 `SessionStart`、`UserPromptSubmit`、`Stop`、`SubagentStart` 与 `SubagentStop`（安装后务必在 Codex 中打开 `/hooks` 信任）。Rollout 文件通过 WebSocket 流式上传并在断线重连时自动按已提交 Turn 去重。[Teleport](/zh/usage/workflows/gateway/#teleport) 会基于最近一个完整上传的已完成或已中止 Turn 复制独立快照到服务端 Thread，本地原会话不受影响。

## 当前限制

- **结构化输出**透传本轮输出 Schema，不含自动重试循环。
- **Driven Prompt 中的图片**暂不支持。
