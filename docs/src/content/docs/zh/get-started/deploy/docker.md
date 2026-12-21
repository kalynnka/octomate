---
title: Docker
description: 适用于 macOS、Linux 与 Windows（PowerShell）的 Docker Compose 部署指南，包含容器内 Agent 登录与 SRT / SBX 注意事项。
---

Docker Compose 部署由两个容器协同运行：

| 容器 | 职责 | 宿主机持久化挂载 |
|---|---|---|
| `octomate` | 核心 Server、Agent、Channel 连接与存储（镜像内置 `Git`、`Node.js`、`Claude Code` 与 `Codex`） | `state/` → `/data`、`agent-home/` → `/home/octomate` |
| `trunkline` | 构建后的 Web 控制台 + Nginx 反向代理，转发 API、OAuth、Hook、MCP 与 WebSocket 到 `octomate` | 无 |

仅 `trunkline` 向宿主机暴露 Loopback 端口（`127.0.0.1:8000`），`octomate` 留在内部 Compose 网络中，且 `trunkline` 不挂载数据库或任何凭据。

:::caution[请保持单实例运行]
Octomate 目前仅支持每个数据库运行一个服务实例（`replicas: 1`），请勿对 `octomate` 容器做多副本扩容。**Windows 用户**推荐直接采用 Docker Desktop（Linux 容器模式），见下方 [Windows（PowerShell）](#windowspowershell) 步骤。
:::

## 1. 初始化部署目录

### macOS 与 Linux（向导模式）

宿主机需安装 `Git`、`uv` 以及 Docker Engine（Compose **2.24.0+**）。`Node.js` 与 Agent CLI 已打包在镜像中，服务端驱动任务无需在宿主机重复安装。

```sh
uv tool install octomate-cli
octomate service init --prepare --target docker
```

按提示选择新的安装目录、端口 `8000`、`Claude Code` 或 `Codex` 以及 `Trunkline`（`DeepSeek Harness` 需自行在镜像中安装其 CLI）。如需基于本地源码检出构建：

```sh
uv run --no-sync octomate service init --prepare --target docker --source "$PWD"
```

生成的目录结构如下：

```text
<installation>/
  app/                 用于构建两个镜像的源码
  compose.yaml         双容器编排、宿主机 Loopback 端口与 UID/GID 挂载
  state/
    config/            六份 YAML 配置文件
    .env               生成的认证 Salt（可选 env_file）
    CONFIGURATION.md   逐项检查清单
    octomate.db        执行 Migration 后生成
    .octomate/         持久化用户 Volume、文件与运行数据
  agent-home/          容器持久化 Home 目录（含 Agent 登录态）
  logs/prepare.log     镜像构建与配置生成日志
```

后续所有 `docker compose` 命令均在 `<installation>/` 目录下执行。

### Windows（PowerShell）

安装 `Git` 与 [Docker Desktop for Windows](https://docs.docker.com/desktop/setup/install/windows-install/) 并切换到 **Linux 容器模式**（宿主机无需安装 Python 或 `uv`）：

```powershell
git clone https://github.com/kalynnka/octomate.git octomate-server
Set-Location octomate-server
New-Item -ItemType Directory state, agent-home
docker compose build
docker compose run --rm octomate python -m octomate_cli.deployment prepare --target docker --port 8000 --agent codex --channel trunkline
```

可将 `--agent codex` 替换为 `--agent claude` 或同时传入两者。保留容器默认的 `user: "1000:1000"`，升级源码时保留 `state/` 与 `agent-home/`。

## 2. 检查配置

对照 `state/CONFIGURATION.md`、[Server 与路径](/zh/get-started/config/server/) 与 [Tentacles 配置](/zh/get-started/config/tentacles/)：

- 无需添加 `type: trunkline` 静态托管块 —— 静态前端由独立的 `trunkline` Nginx 容器托管，`octomate` 容器通过 `type: fastapi` 提供 API。
- `octomate` Dockerfile 默认 `ARG OCTOMATE_EXTRAS=all`（安装全部可选 Tentacle SDK）；如需精简镜像，可传 `--build-arg OCTOMATE_EXTRAS=claude,codex` 仅安装启用的集成。
- 首次本地 HTTP（`http://127.0.0.1:8000`）调试时，在 `state/config/auth.yaml` 中设置 `auth.cookie_secure: false`，接入 HTTPS 后改回 `true`。
- Compose 会自动加载 `state/.env`；由于 YAML 优先级高于环境变量，通过 `.env` 注入 Secret 时请删除 YAML 中的同名占位符。

只读校验配置：

```sh
docker compose run --rm octomate python -m octomate_cli.deployment check
```

:::caution[容器内的 Habitat 限制（SRT 与 SBX）]
在受限的 Docker 运行时中，`srt`（Linux bubblewrap）依赖 unprivileged user namespaces 或 `SYS_ADMIN` 权限，默认往往会被拦截。容器部署建议优先使用 `sbx`（进程外 microVM），或显式放开 `srt` 所需的 Linux Capabilities。
:::

## 3. 在容器内登录 Agent
请**在容器内完成登录**，凭据会持久化在 `agent-home/` 中，重建镜像不会丢失。

### Claude Code

```sh
docker compose run --rm octomate claude auth login
docker compose run --rm octomate claude auth status
```

无人值守场景可通过容器环境变量传入 `ANTHROPIC_API_KEY` 或 `CLAUDE_CODE_OAUTH_TOKEN`（由 `claude setup-token` 生成），切勿写入 Dockerfile 或构建参数。

### Codex

```sh
docker compose run --rm octomate codex -c 'cli_auth_credentials_store="file"' login --device-auth
docker compose run --rm octomate codex login status
```

凭据保存在 `agent-home/.codex/auth.json`。如需通过标准输入使用 API Key 登录：

```sh
docker compose run --rm -e OPENAI_API_KEY octomate sh -c 'printenv OPENAI_API_KEY | codex login --with-api-key'
```

### 私有 Git 仓库访问

模型登录态与 Git 认证相互独立。若 Agent 需要拉取私有仓库，请自行挂载最小权限的 Git 凭据或 SSH 密钥；默认编排不会挂载宿主机 `~/.ssh` 或 Docker Socket。

## 4. 初始化数据库并启动

确认 `/data/octomate.db` 对应 `state/octomate.db` 后，执行 Migration 并启动容器：

```sh
docker compose run --rm octomate alembic -c /app/octomate/migrations/alembic.ini upgrade head
docker compose run --rm octomate alembic -c /app/octomate/migrations/alembic.ini current
docker compose up -d
docker compose logs --tail 100 octomate trunkline
```

生成首个账号的注册邀请链接（如端口不同请同步替换）：

```sh
docker compose exec octomate octomate service invite --url http://127.0.0.1:8000
```

完成注册与登录，在 `Trunkline` 验证 Agent 正常回复，并执行 `docker compose restart` 确认历史记录持久化正常。

## 5. 日常运维命令

| 操作 | 命令 |
|---|---|
| 查看状态 | `docker compose ps` |
| 跟踪 Server 日志 | `docker compose logs -f octomate` |
| 跟踪 Web/Proxy 日志 | `docker compose logs -f trunkline` |
| 重启 Server | `docker compose restart octomate` |
| 停止 Server | `docker compose stop octomate` |
| 重新构建镜像 | `docker compose build` |
| 以新镜像重建容器 | `docker compose up -d` |
| 仅更新 Web UI | `docker compose build trunkline && docker compose up -d --no-deps trunkline` |

升级前请停止容器并同时备份 `state/` 与 `agent-home/`（一并保留数据库、认证 Salt 与 OAuth 密钥），升级后手动执行 `Alembic` Migration，详见 [升级与备份](/zh/get-started/operations/upgrading/)。跨设备访问推荐配合 [Tailscale](/zh/get-started/operations/networking/#tailscale-serve)，本地 Agent 接入见 [接入本地 Agent](/zh/get-started/clients/)。
