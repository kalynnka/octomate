---
title: 手动部署
description: 从 Release 源码检出并手动配置、前台运行 Octomate 服务端。
---

本指南说明如何直接从 Release 检出源码、手动配置并以前台模式或自定义进程守护运行 Octomate。以下命令以 Unix Shell 为例。

## 目录规划

为服务端账号准备独立目录，不要与日常开发仓库混用：

```text
<installation>/
  app/                     Release 检出目录与其 .venv
  config/                  六份 YAML 配置文件（OCTOMATE_HOME）
  .env                     可选的本地设置与 Secret
  octomate.db              SQLite 数据库
  .octomate/               持久化 Volume、Profile 与下载文件
  control/                 服务控制文件
  backups/                 数据库备份
  logs/                    服务日志
```

运行服务端和维护命令时请始终将 `<installation>/` 作为工作目录：`OCTOMATE_HOME` 仅指定配置目录，`.octomate/` 运行数据跟随当前工作目录。（下文 `OCTOMATE_INSTALL_ROOT` 只是 Shell 辅助变量，Octomate 本身不会读取它。）

## 1. 创建安装目录

满足 [环境要求](/zh/get-started/deploy/requirements/)，以服务端账号登录目标 Agent，并安装独立 CLI：

```sh
uv tool install octomate-cli
octomate --version
```

将下方 `octomate-vX.Y.Z` 替换为 [GitHub Releases](https://github.com/kalynnka/octomate/releases) 中的服务端 Release Tag：

```sh
export OCTOMATE_INSTALL_ROOT="$HOME/.local/share/octomate-server"
mkdir -p "$HOME/.local/share"
mkdir -m 700 "$OCTOMATE_INSTALL_ROOT"
cd "$OCTOMATE_INSTALL_ROOT"
mkdir config control backups logs
git clone --branch 'octomate-vX.Y.Z' --depth 1 https://github.com/kalynnka/octomate.git app
uv sync --locked --no-default-groups --extra all --project "$OCTOMATE_INSTALL_ROOT/app" --python 3.13
```

请保留完整仓库（包含 `cli/` 与 `protocol/`）。`--no-default-groups` 仅安装运行依赖，不包含开发或文档依赖组；也可以将 `--extra all` 替换为按需组合（可选：`codex`、`claude`、`inkling`、`lark`、`discord`、`slack`，如 `--extra claude --extra codex`）。

## 2. 设置服务上下文

在每个操作终端中导出以下变量：

```sh
export OCTOMATE_HOME="$OCTOMATE_INSTALL_ROOT/config"
export OCTOMATE_DB_URL="sqlite+aiosqlite:///$OCTOMATE_INSTALL_ROOT/octomate.db"
cd "$OCTOMATE_INSTALL_ROOT"
```

注意绝对路径展开后 `sqlite+aiosqlite:////...` 为四条斜杠，且变量名为单下划线的 `OCTOMATE_DB_URL`。

## 3. 生成或复制配置

### 方式 A：调用配置生成器

```sh
"$OCTOMATE_INSTALL_ROOT/app/.venv/bin/python" -m octomate_cli.deployment prepare \
  --target manual --port 8000 --agent claude --channel trunkline
```

可按需重复传 `--agent`（`claude`、`codex` 或实验性的 `deepseek`）与 `--channel`（`trunkline`、`slack`、`lark`、`discord`）。生成器会写入六份 YAML、在 `.env` 生成全新认证 Salt 并生成 `CONFIGURATION.md`，且不会覆盖非空配置目录或已有 `.env`。

### 方式 B：从内置模板复制

```sh
cp -n "$OCTOMATE_INSTALL_ROOT/app/octomate/config/defaults/"*.yaml "$OCTOMATE_HOME/"
```

取消所需配置块注释并填入三组独立生成的认证 Salt（见 [Server 与路径](/zh/get-started/config/server/)）。

## 4. 核对配置

- **`config/octomate.yaml`** — 保持 `host: 127.0.0.1` 与 `port: 8000`。
- **`config/auth.yaml`** — 本地 Loopback HTTP 设置 `auth.cookie_secure: false`，接入 HTTPS 后改回 `true`。
- **`config/tentacles.yaml`** — 启用一个 Agent（`Claude Code` 用 `default`，`Codex` 用 `user_review`）与 `trunkline`；详见 [Tentacles 配置](/zh/get-started/config/tentacles/)。
- **可选文件** — `providers.yaml`（`Inkling` 用）、`oauth.yaml`（Profile 绑定与 OAuth MCP Connector 用）与 `observability.yaml` 首次启动保持默认即可。

## 5. 校验配置并初始化数据库
先运行[只读配置校验](/zh/get-started/config/server/#只读校验配置)，确认 `OCTOMATE_DB_URL` 指向 `<installation>/octomate.db`。

:::caution[此命令会写入目标数据库]
仅在全新安装时直接执行；如已有历史数据，请先停服并按 [升级与备份](/zh/get-started/operations/upgrading/) 备份后再执行 Migration。
:::

```sh
"$OCTOMATE_INSTALL_ROOT/app/.venv/bin/alembic" \
  -c "$OCTOMATE_INSTALL_ROOT/app/octomate/migrations/alembic.ini" upgrade head
"$OCTOMATE_INSTALL_ROOT/app/.venv/bin/alembic" \
  -c "$OCTOMATE_INSTALL_ROOT/app/octomate/migrations/alembic.ini" current
```

服务端启动时不会自动执行 Migration。

## 6. 构建 Trunkline
```sh
cd "$OCTOMATE_INSTALL_ROOT/app/trunkline"
pnpm install --frozen-lockfile
pnpm build
cd "$OCTOMATE_INSTALL_ROOT"
```

在 `config/tentacles.yaml` 中保留 `type: fastapi` 控制台 Channel，并另加一个带 `static_dir` 绝对路径的 `type: trunkline` 块：

```yaml
  trunkline:
    type: fastapi
    agents: [claude]
  trunkline_web:
    type: trunkline
    static_dir: /home/alice/.local/share/octomate-server/app/trunkline/dist
```

省略 `type: trunkline` 块时 `type: fastapi` API 仍可正常工作，但不会托管前端页面。

## 7. 运行与验证
前台启动 Octomate：

```sh
"$OCTOMATE_INSTALL_ROOT/app/.venv/bin/octomate" service serve
```

在第二个终端验证所有已启用的受保护路由都会拒绝匿名请求（返回 `401`；如使用 `Codex` 或 `DeepSeek` 请替换对应 Hook 路径）：

```sh
curl -i http://127.0.0.1:8000/api/trunkline/health
curl -i -X POST http://127.0.0.1:8000/mcp \
  -H 'Content-Type: application/json' -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
curl -i -X POST http://127.0.0.1:8000/hooks/claude \
  -H 'Content-Type: application/json' -d '{}'
```

已启用的受保护路由应返回 **401**（返回 `503` 表示账号认证尚未配置）。随后前往 [账号与 Token](/zh/get-started/operations/accounts/) 注册账号，在 `Trunkline` 中验证 Agent 回复，接入 [本地 Agent](/zh/get-started/clients/)，并在确认无误后改由你的进程守护工具以相同账号、工作目录和环境变量常驻运行。
