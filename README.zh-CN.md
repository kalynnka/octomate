<p align="right"><a href="README.md">English</a> · <strong>简体中文</strong></p>

# Octomate 🐙

**让你常用的 Agent，在每个工作场景触手可及。**  
*Your agents. Your channels. Your workspaces — wherever you need them.*

> *One brain, eight arms, many minds — and a memory of every session, even the ones you ran without it.* 🐙

[在线文档](https://kalynnka.github.io/octomate/zh/) ·
[核心概念](https://kalynnka.github.io/octomate/zh/get-started/core-concepts/) ·
[快速开始](https://kalynnka.github.io/octomate/zh/get-started/quickstart/) ·
[使用指南](https://kalynnka.github.io/octomate/zh/usage/) ·
[扩展开发](https://kalynnka.github.io/octomate/zh/extend/) ·
[API 参考](https://kalynnka.github.io/octomate/zh/api/)

Octomate 是一个自托管的 Agent 协作与远端执行中枢，将你日常使用的 AI Agent（`Claude Code`、`Codex`、`DeepSeek`、`ACP` 以及内置 `Inkling`）贯通在本机、自建 Server 与多端聊天工具之间。保留原有的终端与 IDE 工作流，随时把本地任务 **Teleport** 到 Server 的隔离 **Habitat** 中继续执行，在 **Trunkline** 中浏览远程文件与 Diff，并通过 Slack、Lark / Feishu、Discord 或 NapCat 实时跟进与审批。

```mermaid
flowchart LR
    Local["本地 Agent<br/>Claude Code · Codex · DeepSeek"] -->|Hooks & Teleport| Core["Octomate Server<br/>Nerve · Reflex · History · MCP Proxy"]
    Channels["多端界面<br/>Trunkline · Slack · Lark · Discord · NapCat"] <-->|Events & Signals| Core
    Core <-->|Sandbox & REH| Habitat["Habitat<br/>Project Volumes · SRT / SBX · 沙箱 IDE"]
```

## 核心特性

- **本地任务一键 `Teleport` 到 Server 接力**：在本机 `Claude Code` 或 `Codex` 中开启的会话，可连同对话历史、Model 与权限配置随时迁移到 Server 异步继续执行，同时保持原本地会话独立完整。
- **面向 Agent 的隔离 `Habitat`，面向人的`沙箱 IDE`**：每个远端任务运行在独立的 `Habitat` 中，基于用户持久化 `Project Volume`（可选 Git `Worktree` 模式）、受限 `Sandbox`（`native` / `SRT` / `SBX`）与隔离凭据 Profile 运行；在 `Trunkline` 中可一键经 OAuth WebSocket SSH（`octomate login --ssh`）将本机 VS Code 直连进隔离沙箱内部，零暴露 SSH 端口即可与 Agent 共享同一份实时环境深度编辑。
- **免 SSH 远程文件浏览、全文搜索与行内 Diff 审查**：直接在 `Trunkline` 工作台中浏览远端 `Habitat` 目录树、搜索文件文本、审阅 Git Diff 并发送行内批注，以及管理 `Skill Packs`、`Artifacts` 与 `MCP Apps`。
- **保留本地习惯，沉淀统一 `History`**：以只读方式自动采集本机原生会话汇入跨端可检索 `History`；通过 `Gateway` 在线程与渠道间灵活 `Summon` 或 `Commission` 其他 Agent，并在任意接入渠道处理审批与提问。
- **统一 `MCP Proxy`**：一次配置 GitHub、Linear、Slack 或任意远程 MCP Server，按用户隔离 OAuth 与 Token，本地和远端 Agent 共享同一套工具。

## 快速启动

> [!NOTE]
> 项目处于早期演进阶段，部分接口与集成能力持续完善中。当前以单实例服务运行（基于 SQLite WAL 与本地存储）；部署形态与演进规划见 [部署分层](https://kalynnka.github.io/octomate/zh/get-started/deployment-tiers/)。

**macOS / Linux CLI：**

```sh
uv tool install octomate-cli
octomate service init --prepare --root ~/.octomate
```

**Docker Compose：**

```sh
git clone https://github.com/kalynnka/octomate.git && cd octomate
docker compose up -d
```

完整安装步骤（含开箱即用的 Agent 安装提示词、macOS `LaunchAgent`、Linux `systemd`、Tailscale / Caddy HTTPS 配置，以及接入本机 `Claude Code` / `Codex` / `DeepSeek`），请参阅 **[快速开始](https://kalynnka.github.io/octomate/zh/get-started/quickstart/)** 与 **[接入本地 Agent](https://kalynnka.github.io/octomate/zh/get-started/clients/)**。

## 支持的集成

| 类别 | 内置支持 |
|---|---|
| **Agents** | [Claude Code](https://kalynnka.github.io/octomate/zh/usage/agents/claude-code/)、[Codex](https://kalynnka.github.io/octomate/zh/usage/agents/codex/)、[DeepSeek Harness](https://kalynnka.github.io/octomate/zh/usage/agents/deepseek/)、[ACP](https://kalynnka.github.io/octomate/zh/usage/agents/acp/)、[Inkling](https://kalynnka.github.io/octomate/zh/usage/agents/inkling/) |
| **Channels** | [Trunkline](https://kalynnka.github.io/octomate/zh/usage/channels/trunkline/)（Web 工作台）、[Slack](https://kalynnka.github.io/octomate/zh/usage/channels/slack/)、[Lark / Feishu](https://kalynnka.github.io/octomate/zh/usage/channels/lark/)、[Discord](https://kalynnka.github.io/octomate/zh/usage/channels/discord/)、[NapCat](https://kalynnka.github.io/octomate/zh/usage/channels/napcat/) |
| **Habitats** | `native`、`SRT`（Seatbelt / bubblewrap）、`SBX`（microVM 沙箱）—— 见 [Habitats & Volumes](https://kalynnka.github.io/octomate/zh/concepts/architecture/habitats-and-volumes/) |
| **MCP Proxy** | [内置 Presets](https://kalynnka.github.io/octomate/zh/usage/mcp/presets/)（GitHub、Slack）、`bare`、`oauth` 与 `oauth_discovery` 远程服务 |

## 扩展与贡献

需要接入新的 Agent 运行时、聊天平台、自定义 UI 客户端、MCP Connector 或 Habitat Provider？

- 先阅读 **[核心概念](https://kalynnka.github.io/octomate/zh/concepts/)** 中的 **[Tentacle Principles](https://kalynnka.github.io/octomate/zh/concepts/protocols/principles/)** 与各层协议契约。
- 按 **[扩展开发](https://kalynnka.github.io/octomate/zh/extend/)** 中的快速指南一步步接入：
  [开发 Agent Tentacle](https://kalynnka.github.io/octomate/zh/extend/guides/agent-tentacle/) ·
  [开发 Channel Tentacle](https://kalynnka.github.io/octomate/zh/extend/guides/channel-tentacle/) ·
  [开发 UI / Client](https://kalynnka.github.io/octomate/zh/extend/guides/ui-client/) ·
  [开发 MCP Connector](https://kalynnka.github.io/octomate/zh/extend/guides/mcp-tentacle/) ·
  [开发 Habitat Provider](https://kalynnka.github.io/octomate/zh/extend/guides/habitat/)。
- 查阅 **[开发环境搭建](https://kalynnka.github.io/octomate/zh/extend/contributing/setup/)** 与静态生成的 **[API 参考](https://kalynnka.github.io/octomate/zh/api/)**。

## 许可证

Copyright © 2026 Lu Hui. 基于 [GNU Affero General Public License v3.0](LICENSE) 开源。
