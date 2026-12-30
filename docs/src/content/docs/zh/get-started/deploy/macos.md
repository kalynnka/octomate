---
title: macOS 服务端
description: 使用交互式向导与 GUI LaunchAgent 在 macOS 上部署常驻 Tier 2a Octomate 服务（端到端完整验证路径）。
---

:::tip[想直接体验开箱即用的 Mac 桌面应用？]
如果在 Apple Silicon Mac 上个人本机使用、不想安装 `uv`、`Python` 或 `pnpm`，请先看 **[桌面应用（macOS）](/zh/get-started/deploy/desktop/)**（Tier 1）。本页适用于需要常驻后台、跨设备访问、接入 IM 渠道或在 Intel Mac 上运行的 **Tier 2a** `LaunchAgent` 服务端部署。
:::

**macOS 是 Octomate 当前经过完整端到端验证的服务端部署路径。** CLI 会初始化独立安装目录，并在当前桌面账号下通过 GUI `LaunchAgent` 托管服务，使 Server 与本地 Agent 共享同一用户会话及登录态。

如果希望直接交给本地 Agent 代为安装，可直接复制 [Quickstart](/zh/get-started/quickstart/#tldr--直接交给你的-agent-部署) 中的提示词。

## 1. 使用向导初始化

先完成 [环境要求](/zh/get-started/deploy/requirements/) 中的依赖安装，并以当前桌面普通用户身份（不要使用 `sudo`）登录一次目标 Agent。随后安装独立运维 CLI 并运行初始化向导：

```sh
uv tool install octomate-cli
octomate --version
octomate service init --prepare
```

按提示选择一个独立的安装目录、Loopback 端口 `8000`、你正在使用的 Agent 以及 `Trunkline`。外部聊天 Channel 可等控制台跑通后再接入。

初始化向导会选中最新的稳定 `octomate-vX.Y.Z` 发布 Tag，克隆到 `app/`、安装锁定依赖并生成：

| 路径 | 作用 |
|---|---|
| `config/*.yaml` | Server 基础配置与已选 Tentacle 配置 |
| `.env` | 新生成的三组认证 Salt |
| `CONFIGURATION.md` | 按你的选择生成的逐项检查清单 |
| `control/io.octomate.server.plist` | GUI `LaunchAgent` 配置文件草稿 |
| `logs/prepare.log` | 初始化过程与构建诊断日志 |

此步骤不会创建数据库或账号、不会构建 `Trunkline`，也不会启动服务。勾选的 `Slack`、`Lark`、`Discord` 默认处于禁用状态，并保留凭据占位符。

<details>
<summary>非交互参数与本地开发检出</summary>

使用默认目录非交互初始化 `Claude Code`、`Codex` 与 `Trunkline`：

```sh
export OCTOMATE_INSTALL_ROOT="$HOME/Library/Application Support/Octomate"
octomate service init --prepare \
  --root "$OCTOMATE_INSTALL_ROOT" --port 8000 \
  --agent claude --agent codex --channel trunkline --yes
```

`--yes` 必须同时提供 `--root`、`--port`、`--agent` 与 `--channel`（不启用 Channel 时传 `--channel none`）。可选 MCP Preset 仅在交互向导中提供。

开发测试时可传 `--source /path/to/checkout` 复制本地 Git 工作树（包含未提交文件，排除被忽略文件）；该模式不属于纯净 Release 安装，不能用于托管升级。

</details>

## 2. 检查并校验配置

在后续每个配置终端中设置以下环境变量，并在安装根目录下执行命令：

```sh
export OCTOMATE_INSTALL_ROOT="$HOME/Library/Application Support/Octomate"
export OCTOMATE_HOME="$OCTOMATE_INSTALL_ROOT/config"
export OCTOMATE_DB_URL="sqlite+aiosqlite:///$OCTOMATE_INSTALL_ROOT/octomate.db"
cd "$OCTOMATE_INSTALL_ROOT"
```

按顺序核对 `CONFIGURATION.md`：

1. **服务地址（`config/octomate.yaml`）** — 保持 `host: 127.0.0.1` 与端口 `8000`。
2. **浏览器登录（`config/auth.yaml`）** — 本机 Loopback HTTP 需设置 `auth.cookie_secure: false`（默认 `true` 要求 HTTPS）。请妥善保留生成的三组认证 Salt。
3. **Agent（`config/tentacles.yaml`）** — 保持所选 Agent 启用，使用标准审批模式（`Claude Code` 为 `default`，`Codex` 为 `user_review`）。
4. **控制台（`config/tentacles.yaml` 中的 `type: fastapi`）** — 确认 `agents` 列表包含已启用的 Agent；构建完成后再添加带 `static_dir` 的 `type: web` 块。
5. **可选 Channel** — 未填完凭据的 Channel 保持禁用。若把凭据放入 `.env`，请删除 YAML 中的同名占位符（YAML 优先级高于环境变量）。

:::note[Driven Run 与本地 Hook 隔离]
Driven Run 会复用 Agent 的登录态，但 Octomate 会隔离继承自本机的 Hook、插件和本地 MCP 配置，以确保远端行为可控。共享工具请通过 [MCP Proxy](/zh/usage/workflows/mcp-proxy/) 统一配置；你本机的 Native Session 仍完整保留原有自定义配置。
:::

同时检查 `control/io.octomate.server.plist`：由于 `launchd` 不会加载你的 Shell Profile，向导会从当前终端捕获 `PATH`、`HOME`、配置/数据库路径以及代理和证书变量。

复核已保存的配置（不会改写文件）：

```sh
octomate service init --prepare --root "$OCTOMATE_INSTALL_ROOT"
```

同时执行[只读配置校验](/zh/get-started/config/server/#只读校验配置)，确认解析出的 `OCTOMATE_DB_URL` 指向当前安装目录下的 `octomate.db`。

## 3. 初始化数据库

:::caution[此命令会写入目标数据库]
继续前请再次确认 `OCTOMATE_DB_URL` 指向新建的数据库文件。如已有历史数据，请先阅读 [升级与备份](/zh/get-started/operations/upgrading/)。
:::

在安装根目录执行：

```sh
"$OCTOMATE_INSTALL_ROOT/app/.venv/bin/alembic" \
  -c "$OCTOMATE_INSTALL_ROOT/app/octomate/migrations/alembic.ini" upgrade head
"$OCTOMATE_INSTALL_ROOT/app/.venv/bin/alembic" \
  -c "$OCTOMATE_INSTALL_ROOT/app/octomate/migrations/alembic.ini" current
```

## 4. 构建 Trunkline

```sh
cd "$OCTOMATE_INSTALL_ROOT/app/app"
pnpm install --frozen-lockfile
pnpm build
cd "$OCTOMATE_INSTALL_ROOT"
```

在 `config/tentacles.yaml` 中保留 `type: fastapi` 控制台 Channel，并另加一个带构建产物绝对路径 `static_dir` 的 `type: web` 块（YAML 不会展开环境变量，且目录必须在启动前存在）：

```yaml
tentacles:
  claude:
    type: claude
    permission_mode: default
  trunkline:
    type: fastapi
    agents: [claude]
  ui:
    type: web
    static_dir: /Users/alice/Library/Application Support/Octomate/app/app/dist
```

## 5. 首次前台运行并注册账号

以前台模式启动服务：

```sh
"$OCTOMATE_INSTALL_ROOT/app/.venv/bin/octomate" service serve
```

另开一个终端（先执行第 2 步的环境变量导出），生成注册邀请链接：

```sh
"$OCTOMATE_INSTALL_ROOT/app/.venv/bin/octomate" service invite --url http://127.0.0.1:8000
```

在浏览器打开链接完成注册并登录，刷新页面确认登录态保持正常。在 `Trunkline` 中向 Agent 发一条测试消息验证登录与执行链路，随后执行[匿名 HTTP 检查](/zh/get-started/deploy/manual/#7-运行与验证)确认受保护路由均返回 `401`。

## 6. 启用 GUI LaunchAgent

按 `Ctrl+C` 停止前台服务，确认 `~/Library/LaunchAgents/io.octomate.server.plist` 未被其他安装占用后，安装并启动服务：

```sh
mkdir -p "$HOME/Library/LaunchAgents"
cp -n "$OCTOMATE_INSTALL_ROOT/control/io.octomate.server.plist" \
  "$HOME/Library/LaunchAgents/io.octomate.server.plist"
chmod 600 "$HOME/Library/LaunchAgents/io.octomate.server.plist"
octomate service start
octomate service status
octomate service verify
```

:::note[桌面登录会话要求]
**该 macOS 桌面账号必须保持登录状态。** 断开 SSH 不会停止 `LaunchAgent`，但注销 macOS 桌面会话会导致服务停止。重启机器后需先登录桌面账号，并根据需要调整系统休眠策略。
:::

## 7. 接入本地 Agent

在运行本地 Agent 的每台设备上按 [接入本地 Agent](/zh/get-started/clients/) 完成配置。当本机新对话能实时出现在 `Trunkline`、Agent 可通过 MCP 调用 `gateway_inspect`，且执行 `octomate service restart` 后登录与对话一切正常时，即部署完成。

## 日常运维命令

如需从其他设备访问，推荐使用 [Tailscale Serve](/zh/get-started/operations/networking/#tailscale-serve)。

| 命令 | 说明 |
|---|---|
| `octomate service status` | 查看 `launchd` 加载状态、PID、版本与目录路径 |
| `octomate service logs --follow` | 实时查看服务 stdout / stderr 日志 |
| `octomate service verify` | 校验数据库 Schema 与受保护 HTTP 路由（不调用模型） |
| `octomate service start` | 启用并启动 `LaunchAgent`（要求 Schema 为最新版本） |
| `octomate service restart` | 重启当前版本服务，不执行 Migration |
| `octomate service stop` | 停止服务并在下次登录时保持禁用，直到再次 `start` |
| `octomate service upgrade` | 备份数据库、升级托管版本、执行 Migration 并重启 |
| `octomate upgrade` | 升级独立的 `octomate-cli` 工具 |

升级前请先阅读 [升级与备份](/zh/get-started/operations/upgrading/)。务必通过独立安装的 CLI 执行 `octomate service upgrade`（不要调用 `app/.venv` 中的版本），前端有变更时需重新构建 `Trunkline`。
