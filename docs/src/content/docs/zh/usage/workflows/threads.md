---
title: Threads 与聊天室
description: 连续 DM、群聊隔离任务 Thread、引用续接、运行中 Steer 跟进，以及各聊天平台的路由差异。
---

用一条 **`Thread`** 承载一项独立任务，并在其中持续回复以保留完整上下文；**聊天室**（`Group Chat` 或平台 DM 窗口）则是容纳多件无关事务的公共入口。

## 在群聊发起，在子线程推进

在共享 `Group Chat` 中 `@` 机器人发起任务时，Octomate 会开启一条**隔离的任务 `Thread`**，并自动摘录最近一段群消息作为背景 Recap（`recap.messages` 默认 `16` 条，`recap.characters` 默认 `1000` 字）。进入子线程后，后续回复会直达负责该线程的 Agent，不再需要重复 `@` 或重新摘录群消息。

> 帮我规划这次发布，先列出本周必须拍板的几个关键决策。

随后在机器人开启的子线程里直接跟进：

> 把这些决策整理成检查清单，并标出还需要我确认的部分。

- **连续 `DM`（默认）：** 在 `Lark / Feishu`、`Discord`、`NapCat` 与 `Trunkline` 上，顶层私聊默认采用 `dm_strategy: "continuous"` —— 消息持续落在同一段长对话中，无需每发一条就新建子线程。
- **分线程 `DM`（`Slack`）：** `Slack` 默认采用 `dm_strategy: "thread"`，每条顶层私聊消息自动开启一条子线程，便于并行跟踪多个主题。
- **引用续接（Quoted task continuation）：** 在 `Group Chat` 中引用或回复早期某条任务消息时，系统会在无原生子线程的平台（如 `NapCat`）直接续接该任务，或在支持子线程的平台平滑分叉到新任务子线程，避免冷启动丢上下文。

:::note[需要已绑定的账号身份]
启动 Agent 任务必须归属已注册的 Octomate 账号（`owner_id`）。请先绑定你的聊天平台 `Profile`（见 [账号与 Token](/zh/get-started/operations/accounts/#绑定聊天平台-profile)）。
:::

## 运行中跟进与 Steer

**Steer 是所有 Channel 通用的能力** —— 遇到长耗时任务时，无需等到当前 Turn 结束，就能在任意接入渠道直接补充要求或纠正方向：

- **所有 Channel 均支持：** 无论在 `Trunkline`、`Slack`、`Lark / Feishu`、`Discord` 还是 `NapCat`，只要在正在运行的 `Thread`（或连续 `DM`）中继续发消息，系统都会推进 `ThreadCursor` 并向活跃任务发送 `NudgeSignal`，无需中断重来。
- **`Trunkline` 专属交互控件：** 在 `Trunkline` 中，当 Agent 正在执行且 Harness 就绪后，底部输入框会同时展示 **Stop（`■`）** 与 **Steer（`↵`）** 按钮（见 **Settings → Preferences → Composer**），按 `Enter`（展开模式下按 `⌘↵` / `Ctrl+↵`）即可直接追发文本、附件或 Diff 行内评审批注。
- **各运行时的处理方式：**
  - **`Codex`：** 原生支持中途注入（`turn.steer`），补充内容会直接送入正在运行的 Turn，并立即推进游标。
  - **`Claude Code`、`Inkling`、`DeepSeek Harness` 与 `ACP`：** 将补充消息记入 `ThreadCursor` 待读队列，待当前 Turn 正常结束后自动衔接开启下一轮处理全部未读补充。
- **仍需等待当前轮结束的操作：** 在 `Trunkline` 修改 `model`、`projects`、`worktree`、`permission_mode`、`effort`，或在已经发起中断（Stop）期间发送新消息，会在当前 Turn 未结束前被拒绝。

## 各平台落点对照

| 发起位置 | DM 策略 | Group Chat 任务落点 |
|---|---|---|
| `Trunkline` | 每条对话均为独立连续私密 Thread | —（每条 Thread 均为私密会话） |
| `Slack` | 每条顶层 DM 开子线程（`thread`） | 挂在首条提问消息下的子线程 |
| `Lark / Feishu` | 一对一连续对话（`continuous`） | 机器人开启的子线程 |
| `Discord` | 一对一连续对话（`continuous`） | 机器人开启的公开子线程 |
| `NapCat` | 一对一连续对话（`continuous`） | 同群内隐式跟踪任务线程（无原生子线程） |
| 本地 Native 会话 | 本机 CLI / IDE 会话（实时 Tail 至 `Trunkline`） | — |

## 平台细节与归属规则

- **`Slack` 与 `Lark / Feishu`：** 启用 `mention_only` 时，在群聊开新任务必须 `@` 机器人；在活跃任务子线程外仅回复机器人消息不算 `@`。
- **`Discord`：** `@` 机器人或直接回复机器人消息均可触发。服务器频道内新建的任务子线程默认公开，敏感事务请改用 DM 或私有子线程。
- **`NapCat`：** 启用 `mention_only: true` 时每次群内请求都需 `@` 机器人；私聊无需 `@`。引用回复保留在同一聊天中，不创建子线程。
- **`Trunkline`：** 每条会话本身就是独立私密 Thread，无需 `@`。
- **切换 Agent 或跨端协作：** 同主题直接回复续跑；换 Agent 用 [Summon](/zh/usage/workflows/gateway/#summon)；私密任务跨端或转到 Server 用 [Teleport](/zh/usage/workflows/gateway/#teleport)；群聊转私聊用 [Scheme](/zh/usage/workflows/gateway/#scheme)。
- **历史可见范围：** 仅包含你通过已绑定 Profile 实际参与过的对话 —— 仅仅加入某个群聊并不会把群里无关的历史记录暴露给你的账号（见 [History](/zh/usage/workflows/history/)）。
