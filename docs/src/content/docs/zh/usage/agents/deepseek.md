---
title: DeepSeek Harness
description: 实验性 DeepSeek Harness（dsh）集成：Driven Run、Native Session 采集与运行时命令。
---

:::caution[实验性功能]
`type: deepseek` 仍处于实验阶段，支持基本驱动与本地采集，但部分能力尚未补齐，见 [当前限制](#当前限制)。
:::

`type: deepseek` 由 Octomate 自行托管一个独立的 `dsh web` 子进程，通过 HTTP 与多路复用 WebSocket 通信（不会附着到你本地已启动的 `dsh` 守护进程）。

## 配置与启用

在服务端账号下安装 `dsh`（验证版本 `0.2.1-rc.2`）并配置模型与凭据：

```sh
npm install --global @deepseek-ai/dsh@0.2.1-rc.2
```

在 `config/tentacles.yaml` 中添加：

```yaml
tentacles:
  deepseek:
    type: deepseek
    executable: dsh
    port: 3081                   # 子进程端口；本地 dsh 保留 3080
    dsh_home: ~/.dsh             # 仅共享 settings.yaml、.credentials.yaml、sessions 与 attachments
    permission_mode: workspace-write
    agent_preset: ~
    extra_args: []
    browser_url: ~
    approval_timeout: 3600
    ready_timeout: 60
```

子进程使用独立的临时 `DSH_HOME`，仅从 `dsh_home` 共享上述四项（本机插件、Hooks 与 MCP Server 保持隔离）。本地会话接入见 [接入本地 Agent](/zh/get-started/clients/)，完整字段见 [API 参考 → Agents Config](/zh/api/config/agents/)。

## Driven Run

- 支持通过 `todo_write` 更新任务清单、运行中通过 `/permission` 切换权限模式、同步会话标题以及基于事件流的审批/提问卡片。
- 默认 `workspace-write` 限制 Workspace 外的写入（临时目录除外），但**不限制** Workspace 外的读取或外部程序执行。
- 每次发送 Prompt 前先切换 Model 与 Effort；运行级指令拼接在 Prompt 正文前。

## 运行时命令

命令发现需要已有原生 DSH Session 与活跃连接：

| 命令 | 处理方式 |
|---|---|
| `/compact` | 交由 DSH 执行并返回结果 |
| `/plan`、`/plan off`、`/plan <message>` | 切换原生 Plan 状态或立即触发受记录执行 |
| `/permission` | 原生控制并同步更新 Octomate 持久化权限模式 |
| `/feedback <text>` | 记录反馈并直接返回确认，不创建模型 Turn |
| `/fork` | 暂禁用（待复制会话支持独立 Octomate Workspace） |
| Session Log Export | 暂禁用（请在 DSH Web UI 导出） |
| `/goal` | 不暴露 |

## Native Session

通过 `octomate deepseek hooks install` 接入 Claude 方言 Bridge（`UserPromptSubmit` 与 `Stop`），再由 Tail 轮询本地 `dsh` Gateway（需先配置 `octomate configure --dsh-url ...`）按事件序号上传。Subagent 子会话目前会被 Tail 跳过。

## 当前限制
- **Driven Run 暂无 Octomate MCP 工具与 Gateway 能力**（需在 `Trunkline` 先绑定项目）。
- **不支持 Teleport 与 Deferral 恢复。**
- **不支持结构化输出**，仅支持纯文本 Prompt。
- **事件 WebSocket 断开不会自动重连**（需重启 Octomate 恢复）。
- 若 Octomate 被 `SIGKILL` 强杀，可能遗留占用 `3081` 端口的 `dsh web` 子进程。
