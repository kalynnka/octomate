---
title: 权限模式
description: 按对话粒度控制 Claude Code、Codex、DeepSeek Harness、Inkling 与 ACP 的工具自主权限与审批策略。
---

权限模式决定 Agent 哪些工具调用可以自动放行、哪些必须暂停等待你审批。建议始终从各 Agent 的保守默认模式起步，仅在具体任务需要时按对话放宽。

## 切换当前对话的权限模式

在 `Trunkline` 中打开任意服务端驱动对话，直接从底部输入框旁的权限控件选择目标模式。切换后对该对话的后续操作生效（包括 Slash Command 触发的执行）。

- **单次放行 vs 全局放宽：** 如果只想放行当前这一步，请直接答复对应的[审批卡片](/zh/usage/workflows/approvals/)，不要轻易把整条对话调到宽松模式。
- **各运行时生效时机：**
  - **`Claude Code` 与 `DeepSeek Harness`：** 支持在运行中途即时生效。
  - **`Inkling`：** 在下一次工具挂起检查时生效。
  - **`Codex`：** 线程已加载时立即同步给运行时，并从下一轮 Turn 起生效。
  - **不溯及既往：** 调整模式不会撤销已经执行完的工具，也不会自动答复已经弹出的审批卡片。
- **本地 Native 会话：** 权限由你本机 Agent 界面自行控制；Octomate 只做同步记录，不会改动本机设置。

## 各 Agent 权限模式对照

| Agent | 默认起步模式 | 常见其他模式 |
|---|---|---|
| `Claude Code` | `default` | `plan`（只做规划分析）、`acceptEdits`（自动放行文件编辑）以及所装 Claude Code SDK 提供的其他模式 |
| `Codex` | `user_review` | `auto_review`（自动代为审查批准）、`full_access`（解除常规沙箱与审批拦截） |
| `DeepSeek Harness` | `workspace-write` | Harness 提供的预设，包括 `danger-full-access` |
| `Inkling` | `default` | `dontAsk`（不弹窗，直接**拒绝**需审批的工具并自行假设）、`bypassPermissions`（免审批自动放行工具） |
| `ACP` | 由 Provider 定义 | 启动时从接入的 `acp_agent` 动态探测 |

:::note[不弹窗并不等同于更高权限]
不同 Agent 的模式名称含义并不完全等价。例如 `Inkling` 的 `dontAsk` 会直接**拒绝**受限工具调用以跳过人工确认，可能导致部分步骤未执行 —— 结束后请留意它的假设与跳过说明。
:::

## 如何选择合适的自主度

- 涉及破坏性 Shell 命令、外部写操作 MCP Connector 或敏感环境变更时，请保持审核开启。
- 即使在默认保守模式下，该模式本身已允许的只读工具仍会直接执行，不会弹出卡片。
- 想减少某个特定工具的重复弹窗又不想全面放开时，优先在审批卡片上点 **Allow for session（本会话允许）**。
