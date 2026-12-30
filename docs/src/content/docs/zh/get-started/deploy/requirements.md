---
title: 环境要求
description: 在 macOS、Linux 或 Docker Compose 上部署和运行 Octomate 所需的宿主机依赖。
---

首次部署建议先启用一个 Agent（`Claude Code` 或 `Codex`）以及 `Trunkline`。跑通第一次对话后，再按需接入外部聊天 Channel、`OAuth` 应用与跨设备网络。

:::tip[使用 Apple Silicon macOS 桌面应用？]
[桌面应用（macOS）](/zh/get-started/deploy/desktop/) 已内置 `Python 3.14` 运行时与预构建 `Trunkline`，**无需**在本机预先安装 `uv`、`Python` 或 `pnpm`（后续启用 `SRT` 或基于 Node 的运行时才需要）。抱歉 —— 桌面应用目前仅支持 Apple Silicon macOS；Linux、Windows 与 Intel Mac 用户请参考下方服务端依赖。
:::

:::caution[当前仅支持单实例部署]
Octomate 目前按每个数据库一个服务实例运行（`replicas: 1`），演进规划见 [部署分层](/zh/get-started/deployment-tiers/)。
:::

## 依赖清单

| 依赖项 | 所需环境 | 用途 |
|---|---|---|
| [uv](https://docs.astral.sh/uv/getting-started/installation/) | 原生 Server、macOS/Linux 初始化向导主机与本地 Client 机器 | 安装 `octomate-cli` 与锁定版本的 Python 依赖 |
| `Git`（可选 Worktree 需 2.48+） | 原生 Server 或 Docker 构建主机 | 拉取发布 Tag，并支持在 `Project Volume` 内按需启用相对路径 Git `Worktree` |
| `Python 3.12+` | 原生 Server（Docker 镜像已内置） | 最低运行要求；手动部署通过 `uv` 指定 Python 3.13 |
| 目标 Agent CLI 及其登录态 | 运行对应 Agent 的每台机器 | 本机 Native Session 使用本机登录态；Server 驱动任务使用服务端账号登录态 |
| `Node.js 22.12+`（推荐 24）与 `pnpm` | 原生构建 `Trunkline` 或运行 `SRT` / `dsh` / `codex-acp` 的主机（Docker 已内置） | 构建 Web 控制台及运行基于 Node 的沙箱与运行时；纯无头 API 服务可省略 `pnpm` |
| `Docker` 与 `Compose 2.24.0+` | Docker 构建与运行主机 | 构建镜像并管理持久化挂载目录 |
| `VSCodium REH`（`1.143.17232+`）*（可选）* | 运行 `native` / `SRT` `ManagedHabitat` 的服务端 | 支撑 `Trunkline` 远程文件浏览、全文搜索、Git Diff 审查与本机 IDE 桥接 |
| `SRT`（`@anthropic-ai/sandbox-runtime`）*（可选）* | 启用 `type: srt` 的 macOS 主机 | 系统级 Seatbelt 沙箱隔离，用 `octomate habitat setup srt --check` 校验 |
| `Docker SBX`（`0.51.0`）*（可选）* | 启用 `type: sbx` 的主机 | 按用户隔离的持久 microVM 沙箱，用 `octomate habitat setup sbx` 校验（强制关闭 `ssh.agentForwardingEnabled`） |
| `Tailscale Serve` 或 `Caddy` / `Nginx` *（可选）* | 跨设备访问与 OAuth | 为 `Trunkline`、`octomate login`、MCP OAuth 与 `Habitat SSH` WebSocket 提供私有 HTTPS 入口 |

## 登录态与包边界

- **请以运行服务的普通账号登录 Agent，不要使用 `sudo`。** 笔记本上的本机登录态不会自动同步到另一台 Server。Docker 部署请在容器内完成登录并保存到[持久化 Agent Home](/zh/get-started/deploy/docker/#3-在容器内登录-agent)。
- **将 `octomate-cli` 保持为独立的 `uv` tool。** 仓库独立发布五个组件：`octomate`（Server，内含 CLI）、`octomate-cli`（运维与客户端 CLI）、`octomate-protocol`（共享线协议契约）、`octomate-web`（预构建 `Trunkline` 前端包）与 `octomate-app`（Apple Silicon macOS 桌面应用 `.dmg`）。macOS 托管服务端升级会拒绝从服务自身的 `.venv` 中执行。

## 选择部署方式

- [桌面应用（macOS）](/zh/get-started/deploy/desktop/) — 开箱即用的 Tier 1 本地桌面应用，内置 Python 与 `Trunkline`（抱歉 —— 目前仅支持 Apple Silicon macOS）。
- [macOS 服务端](/zh/get-started/deploy/macos/) — 完整端到端验证的 `LaunchAgent` 服务端路径。
- [Linux](/zh/get-started/deploy/linux/) — 在服务账号下运行 `systemd --user` 服务。
- [Docker](/zh/get-started/deploy/docker/) — Docker Compose 容器化部署（**Windows** 推荐路径，通过 Docker Desktop Linux 容器运行，服务端初始化无需宿主机安装 Python 或 `uv`）。
- [手动部署](/zh/get-started/deploy/manual/) — 从源码检出并在前台运行，适合接入自定义进程守护方案。
