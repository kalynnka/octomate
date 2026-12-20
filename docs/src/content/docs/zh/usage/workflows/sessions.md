---
title: 会话模式
description: 对比本地 Native 会话与服务端驱动的 Channel 会话，了解双向切换、Turn ID 去重及离线补录机制。
---

Octomate 支持两种互补的工作方式，并让你在两者之间平滑流转、不丢上下文：

- **Native 会话（本地原生）：** 继续在本机终端、App 或 IDE 中直接使用熟悉的工具，通过 [Hooks + Tailer](/zh/get-started/clients/) 将提示词和完整 Transcript 实时同步进 Octomate。
- **Driven 会话（服务端驱动）：** 通过 `Trunkline`、`Slack`、`Lark / Feishu`、`Discord` 或 `NapCat` 发起任务，由 Server 在隔离的 `Habitat` 与受管 Workspace 中执行。

## 通过 Channel 发起任务（Driven 会话）

在 `Trunkline` 新建对话，选好 Agent、Model、Effort 以及（涉及文件时）目标 `Project` 后发送首条指令；或在 `Slack`、`Lark / Feishu`、`Discord`、`NapCat` 中私聊或 `@` 机器人发起。

> 对比这三份方案，指出各自的运维取舍，并给出下一步可执行建议。

发出指令后可以放心关闭浏览器或切去处理别的事，回头随时查看结果、审阅文件 Diff 或答复待处理的审批卡片。同一主题在原 Thread 回复续跑（任务运行中亦可直接在任意 Channel 的该 Thread 里用 **Steer** 跟进补充），换新主题时另开一条 Thread。

## 保留本地工具习惯（Native 会话）

完成 [接入本地 Agent](/zh/get-started/clients/) 后，照常在本机终端或 IDE 使用 `Claude Code`、`Codex` 或 `DeepSeek Harness` 即可：

- 本地会话完整保留你的本机插件、自定义配置、环境变量与本地目录。
- 随时打开 `Trunkline` 统一查阅采集到的本地会话，或让任意 Agent 通过 [History](/zh/usage/workflows/history/) 跨端检索。
- 在 `Trunkline` 中查看 Native 会话是**只读**的，不会接管你本机的进程。如果要把任务交到 Server 继续跑，请使用 [Gateway 的 Teleport 或 Summon](/zh/usage/workflows/gateway/)。

## 两种模式对比

| 维度 | Native 会话（本地） | Driven 会话（服务端 / Channel） |
|---|---|---|
| 运行位置与文件 | 你的本机与本地目录 | Octomate Server 与隔离 `Habitat` / `Project Volume` |
| 工具与 MCP | 本机插件、本地 Shell 及已装的 `Octomate MCP` | Octomate 内置工具与你配置的 [MCP Proxy](/zh/usage/workflows/mcp-proxy/) 服务 |
| 审批与提问 | 在本地 Agent 原生界面答复 | 在聊天 Channel 或 `Trunkline` 卡片答复 |
| 连续性 | 在 `Trunkline` 只读查阅；可一键 **Teleport** 到 Server | 按 Turn 持久化，离开页面后继续在 Server 异步执行 |

:::note[本地插件与服务端 MCP 互不自动继承]
本机 IDE 插件和本地 stdio MCP 不会自动带入服务端驱动会话。如果在 Channel 中缺少某个常用外部服务，请在 [MCP Connectors](/zh/usage/mcp/) 中接入对应远端服务。（服务端驱动的 `DeepSeek Harness` 暂不支持 `Octomate MCP`。）
:::

## 在 Native 与 Driven 之间切换

- **本地 → Server（`Teleport`）：** 将活跃的本地 `Claude Code` 或 `Codex` 会话（连同最近一轮已完整上传的 Turn、Model、Effort 与权限模式）分叉为一条独立的服务端驱动 Thread，原本地会话保持完好可用。
- **Driven → 本地（Turn ID 自动去重）：** 在本机原生客户端恢复一段曾由 Octomate 驱动的 `Claude Code`、`Codex` 或 `DeepSeek` 会话时，Native 采集会识别运行时 Turn ID，仅在 Native Thread 中记录新增的本地 Turn，不会把原本已落库的 Driven Turn 重复采集。重启或重连 Server 均保持此去重语义（也不会搬走原 Channel Thread 里的历史）。
  - 若某轮 Driven Run 在上报运行时 Turn ID 前意外中止，后续原生采集可能无法按 ID 匹配去重。

## 本地会话未出现在 `Trunkline` 怎么办？

Server 离线期间在本机跑过的会话，仅打开 `Trunkline` 不会自动回补。网络恢复后：

1. 在该本地会话再发一条新提示词，触发 Hook 重新拉起 Tailer；
2. 或在本机直接用 CLI 手动补录离线 `Claude Code` Transcript：

```sh
octomate claude tail --session <session-id> --path /path/to/transcript.jsonl
```

如果发新提示词后仍未出现，请核对 `octomate login`（或 `cli.toml`）与 [接入本地 Agent](/zh/get-started/clients/) 中的排查表。
