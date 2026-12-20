---
title: 速览
description: 3 分钟建立 Octomate 完整心智模型 —— 在部署和使用前先读懂 Tentacle、Chat / DM / Group Chat / Thread、Habitat 与 Volume、Project、Gateway 和 Trunkline。
---

Octomate 在配置、`Trunkline` 与各篇使用指南中会反复用到一组核心概念。开始部署或阅读使用指南前花 3 分钟扫一遍本页，后续所有章节都会一目了然。

:::tip[支持概念词典悬停查询]
正文里带有虚线下划线的概念词均已接入文档词典 —— 鼠标悬停（或键盘聚焦 / 移动端轻点）即可查看简明释义并直达详情页。
:::

```mermaid
flowchart LR
    Surfaces["Channel Tentacles<br/>Trunkline · Slack · Lark · Discord · NapCat"] <--> Core["Octomate Server<br/>Threads · History · Gateway · MCP Proxy"]
    Core <--> Agents["Agent Tentacles<br/>Claude Code · Codex · DeepSeek · ACP · Inkling"]
    Agents <--> Habitat["Habitat (native / SRT / SBX)<br/>Project Volumes · Profiles · REH · SSH"]
    Core <--> MCP["MCP Tentacles<br/>GitHub · Linear · Custom MCP"]
```

## Tentacle

在 Octomate 中，所有由服务端托管生命周期的外部集成统称为 **Tentacle**，统一声明在 `tentacles.yaml` 的 `tentacles:` 下，共分三类：

| 类型 | 职责 | 内置实现 |
|---|---|---|
| **Agent Tentacle** | 封装 AI Agent 运行时，驱动轮次执行、流式输出、处理审批并可选采集本机原生 CLI 会话 | `Claude Code`、`Codex`、`DeepSeek Harness`、`ACP`、内置 `Inkling` |
| **Channel Tentacle** | 对接人类交流的聊天平台或前端工作台，将消息转发给 Agent 并渲染回复与卡片 | `Trunkline`（Web 工作台）、`Slack`、`Lark / Feishu`、`Discord`、`NapCat` |
| **MCP Tentacle** | 管理员声明的上游远程 MCP 服务模板，用户按需安装并授权一次即可跨端复用 | 内置 `GitHub` / `Slack` Preset、`bare`、`oauth`、`oauth_discovery` |

每个 `Channel Tentacle` 通过 `agents: [...]` 绑定一个或多个 `Agent Tentacle` ID：排在第一位的 Agent 默认响应新对话，而所有已绑定 Agent 下的全部 Model 均可随时切换使用。

## Native 与 Driven

文档中高频出现的 **`Native`** 与 **`Driven`** 区分的是「谁在拉起并驱动这个 Agent」：

| 维度 | `Native`（本地原生会话） | `Driven`（服务端驱动会话） |
|---|---|---|
| **发起与驱动方** | 由你在本机终端、App 或 IDE 中直接启动与操控（如 `Claude Code`、`Codex`、`DeepSeek`） | 由 Octomate Server 响应 `Trunkline` 或聊天 Channel 的消息自动启动与驱动 |
| **运行环境与文件** | 运行在你的本机，直接操作本地文件、保留本机插件与配置 | 运行在 Server 的隔离 `Habitat` 与受管 `Workspace` / `Project Volume` 中 |
| **Octomate 的角色** | 通过 Hooks + `Tailer` **只读旁路采集**进 `Trunkline` 与 `History`，不接管本机进程；安装 `Octomate MCP` 后可主动调用 `Gateway`、历史检索与 `MCP Proxy` | 全程掌管执行周期：实时流式推送、在 `Trunkline` / IM 渲染审批与提问卡片、支持运行中 `Steer`、中断与跨端移交 |
| **双向流转** | 随时通过 **`Teleport`** 将活跃 `Claude Code` / `Codex` 会话连同历史与配置分叉到 Server 转为 `Driven` 异步续跑 | 在本机恢复曾由 Server 驱动的会话时，按 Turn ID 自动去重，仅补充采集新增的本地轮次 |

:::note[区分 `Native` 会话与 `native` Habitat Provider]
作为会话模式时，**`Native`** 指你在本机自行运行的客户端会话；而在服务端 `habitats:` 配置里，小写的 **`native`** 指直接运行在 Server 宿主机上（不套 `SRT` 或 `SBX`）的 Habitat Provider —— 后者承载的依然是服务端 **`Driven`** 任务。
:::

## Chat、DM、Group Chat、Thread 与 Conversation

Octomate 将**聊天场所**与**独立任务单元**清晰区分开来：

- **DM（私聊）**：你与机器人的 1 对 1 私人对话。默认采用 **`continuous` 策略**（`Lark`、`Discord`、`NapCat`、`Trunkline`），连续消息保持在同一会话上下文中，不会每发一句就新开子线程；`Slack` 则采用 `thread` 策略，每条顶层私聊按主题开启独立子线程。
- **Group Chat（群聊）**：多人共享的群组或频道（`Slack` 频道、`Lark` 群组、`Discord` 文字频道、`NapCat` 群聊）。`@` 机器人时会截取近期群消息摘要（`recap`）作为背景，开启一条**独立的任务 `Thread`**，避免不同话题串味；引用回复先前某条任务消息则会延续或分叉对应任务。
- **Thread**：Octomate 中的任务单元与持久化聊天账本。每条 `Thread` 归属于一名已注册用户，最多绑定一个主 `Project`（及可选附加项目），并在跨端 `History` 中可被检索。
- **Conversation**：单条 `Thread` 内某个 `Agent Tentacle` 对应的模型消息流与外部运行时会话（`external_id`、Permission Mode 与 Effort 配置）。在同一 `Thread` 中把任务从 `Claude Code` 交给 `Codex`，会在该 `Thread` 下新建一条属于 `Codex` 的 `Conversation`。

## Habitat、Volume、Profile、REH 与 SSH

服务端驱动 Agent 执行任务时，不会直接散落在宿主机目录里，而是运行在受管 **Habitat** 中：

- **Habitat**：面向单个用户的远端执行环境 —— 对 Agent 提供持久化存储与沙箱隔离，对人提供远程文件浏览与本机 IDE 接入。在 `octomate.yaml` 的 `habitats:` 下按名称配置：
  - **`native`**：直接在宿主机运行，依赖各 Agent Harness 自身的原生沙箱。
  - **`srt`**：通过 Anthropic 的 `@anthropic-ai/sandbox-runtime` 实施系统级文件与域名隔离（目前已在 macOS 上验证可用）。
  - **`sbx`**：基于不可变 `@sha256` 镜像为每位已注册用户运行独立的持久化 microVM，由宿主代理托管凭据。
- **Volume**：位于 `.octomate/volumes/<owner_id>/` 下的持久化用户存储卷，按用途挂载进 `Habitat`：`projects/<id>`（具名项目）、`tree/<id>`（临时对话目录）、`environments/`（可复用依赖环境）、`attachments/`（附件）以及 `profiles/<provider>/`（凭据主目录）。
- **Profile**：按 Habitat Provider 物理隔离的专属 Home 目录（`volumes/<owner_id>/profiles/<provider>`），配合 `protected_paths` 防止各运行时凭据在 `native`、`SRT` 与 `SBX` 之间串读泄漏。
- **REH（Remote Extension Host）**：运行在 `Habitat` 内的 VSCodium 远程宿主（`1.143.17232+`），同时驱动 `Trunkline` 的远程文件浏览器、全文搜索、Git Diff 审查与受管命令执行 RPC。
- **Habitat SSH 与沙箱 IDE**：通过 `octomate login --ssh` 配置经 OAuth 鉴权的 WebSocket OpenSSH 隧道（`/api/threads/{thread}/workspace/ssh`），无需在服务端暴露 SSH 端口即可从 `Trunkline` 一键拉起直连隔离 `Habitat`（含 `SRT` / `SBX` microVM）内部的**沙箱 IDE**（VS Code `Remote-SSH`）或终端，与 Agent 实时共享同一份运行环境。

## Project 与 Workspace

- **Project**：归属单个用户的具名持久化 `Volume`，可在 `Trunkline` 或通过 MCP（`projects_create` / `projects_promote`）创建与管理。Project 本身就是一块持久化目录，里面的 Git 仓库、分支和文件完全由你和 Agent 在 Habitat 中自由管理。
- **Workspace**：单次执行时组合挂载给 Agent 的完整存储视图（主 `Project` 或临时对话目录、可选 `additional_projects`、`environments`、`attachments` 与用户 `Profile`）。
- **Worktree（可选）**：当需要在同一个 Git `Project` 下并行跑多条互不干扰的 `Thread` 时，可为 Thread 启用 **Worktree 模式**，在 Project Volume 内部创建独立的 `.worktrees/<thread_id>`（要求 Git 2.48+）。
- **Promote（转正为 Project）**：未绑定项目的普通对话会获得一个临时 `tree` Volume；如果聊着聊着产生了值得长期保留的产出，可直接调用 `projects_promote` 原地转正为具名 `Project`，无需搬迁任何文件。

## Gateway

**Gateway** 负责在不丢上下文的前提下跨 Agent、跨 Channel、跨机器流转任务：

- **`Teleport`**：将本机（`Claude Code` / `Codex`）或私密渠道中的活跃会话，连同历史记录、Model 与权限配置分叉迁移到 Server `Habitat` 或另一私密 Channel 异步继续执行。
- **`Summon`**：携带整理好的任务简报，唤起另一个 `Agent Tentacle` 接手当前任务或并行开启新 Thread。
- **`Scheme`**：把共享 `Group Chat` 中讨论的话题整理为简报，转入私聊或 `Trunkline` 私有 Thread 继续处理。
- **`Commission` / `Whisper`**：供 `Inkling` 以非交互方式后台委派其他 Agent 执行子任务并按需追问。

## Artifacts

**Artifact** 是归属单个用户的持久化交付物，独立于单条对话存在，可通过 `Octomate MCP` 增删改查并在各端安全预览：

- **`FileArtifact`：** 经 `artifact_create` 保存的文本或二进制交付文件，带归属者鉴权下载与预览卡片。
- **`HtmlArtifact`：** 静态 HTML 报告、图表或 `Codex` 可视化快照，在独立沙箱 Origin（`artifacts.sandbox_origin`）中隔离渲染，支持 `Trunkline` 内嵌与全屏查看。
- **`McpAppArtifact`：** 上游 `MCP Proxy` 工具返回或从本地 `Codex` / `Claude Code` 自动捕获的交互式 **`MCP Apps`**，在 `Trunkline` 中以交互卡片回放并在 IM 渠道附带鉴权跳转链接。

## Trunkline、MCP Proxy 与 Skill Packs

- **`Trunkline`：** Octomate 原生 Web 工作台 —— 汇聚统一 `Thread` 时间线、实时流式输出、审批卡片、远端文件浏览与搜索、Git Diff 与行内批注审查、项目管理以及 `MCP` / `Skill Pack` / 账号设置。
- **`MCP Proxy`：** 按用户统一管理远程 MCP 连接与 OAuth 令牌，支持持久化工具目录、排序工具检索与上游 `MCP Apps` 回调。
- **`Skill Packs`：** 从 GitHub、Vercel `npx skills add`、ZIP 或文件安装标准 Agent Skills 包（`SKILL.md`），按用户隔离并经 `Octomate MCP` 供各 Agent 按需发现与读取。

了解完这些概念，可以前往 [Quickstart](/zh/get-started/quickstart/) 启动服务，或直接浏览 [使用指南](/zh/usage/)。
