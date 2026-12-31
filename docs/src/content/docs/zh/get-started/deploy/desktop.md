---
title: 桌面应用（macOS）
description: 开箱即用的 Tier 1 本地桌面部署 —— 自动探测本机 Agent、后台导入历史对话、引导式 Habitat 安装，以及本地 Telemetry 与 Config 管理。
---

**Octomate Desktop** 是 Octomate 的 **Tier 1** 本地桌面部署形态：独立打包的 macOS 应用，内置本地 `Octomate` 服务、隔离的 `Python 3.14` 运行时与预构建的 `Trunkline` 工作台。下载磁盘镜像并拖入 `/Applications` 即可使用，无需在宿主机预先安装 `Python`、`uv` 或 `pnpm`。

:::note[非常抱歉 —— 目前仅支持 Apple Silicon macOS]
向 Linux、Windows 与 Intel Mac 用户致歉：桌面应用目前**仅提供 Apple Silicon（`arm64`）macOS 安装包**，跨平台桌面版本尚未就绪。在此之前，欢迎使用 [Linux（`systemd`）](/zh/get-started/deploy/linux/)、[Docker Compose](/zh/get-started/deploy/docker/)（含 Windows Docker Desktop 方案）或 [macOS 服务端（`LaunchAgent`）](/zh/get-started/deploy/macos/) —— 所有 Tier 2 部署在浏览器中提供完全一致的 `Trunkline` 工作台体验。
:::

## 1. 下载与安装

1. 前往 [GitHub Releases](https://github.com/kalynnka/octomate/releases) 中最新的 `octomate-app-vX.Y.Z` 发布页，下载 `Octomate-<version>-macos-arm64.dmg`（以及可选的 `.sha256` 校验文件）。
2. *（可选）*校验安装包完整性：

   ```sh
   shasum -a 256 -c Octomate-X.Y.Z-macos-arm64.dmg.sha256
   ```

3. 打开磁盘镜像，将 **Octomate.app** 拖入 **Applications（应用程序）** 目录。

:::caution[首次启动提示（Ad-hoc 签名）]
当前桌面端构建采用 **Ad-hoc 签名，尚未经 Apple 公证（Notarization）**，macOS Gatekeeper 在首次打开时可能会拦截启动。如果系统提示无法验证开发者，请前往 **系统设置 → 隐私与安全性**，在安全性区域点击 **仍要打开**。
:::

## 2. 首次启动向导

首次打开 Octomate 会进入简短的三步初始化向导，完成后直接进入 `Trunkline`：

1. **欢迎页** — 输入希望 Octomate 称呼你的名字或昵称。桌面端会自动在 `config/auth.yaml` 中启用仅限 Loopback 的无密码本地账号认证（`auth.local.enabled: true`），无需邀请链接或设置密码。
2. **自动探测本机 Agent** — Octomate 会并发检测本机已安装的 `Codex`、`Claude Code` 与 `DeepSeek` CLI 及其登录状态。
   - 已检测到登录态的 Agent 默认勾选，直接复用你本机的原有登录态与 Host Profile，不会复制凭据。
   - 取消勾选某个已探测到的 Agent，会在 `config/tentacles.yaml` 中写入 `enabled: false` 记录以在重启后保持关闭；删除该禁用块并重启即可恢复自动探测。
   - 未安装或未登录的 CLI 会显示内联指引。即使本机暂未检测到任何 CLI 也可以先进入应用，之后完成登录并重启，或借助内置 `configure-provider` 技能配置内置 `Inkling`。
3. **后台导入历史对话** — 选择是否从已勾选的 Agent 复制过往对话（**最近 7 天**、**最近 30 天**、**全部时间**，或**跳过**）。
   - 导入复用与 CLI 相同的 `octomate <agent> import` 并发流式流程，在后台静默运行，不阻塞当前工作，也不会修改原始本地记录。
   - 导入的 Thread 会保留原始历史时间戳且不触发刷屏通知；在顶部标题栏的通知铃铛中可随时查看实时对话数与消息数进度。

### 按需安装依赖

确认选择后，桌面端会使用内置 Python 仅为你启用的 Agent 安装锁定版本的 Python SDK 依赖包至 `~/.octomate/dependencies/`（位于已签名 `.app` 外部），并优先复用你本机已安装的 Agent CLI 可执行文件。已缓存的依赖分组在后续启动时会直接跳过；若因网络中断安装失败，可直接点击 **Try Again** 重试，无需重填向导。

后续再次打开 Octomate 会直接跳过向导进入 `Trunkline`。

### 后续添加或调整 Agent

安装受支持的 CLI 并登录后，在本地应用中点击 **Settings → Agents → Rescan**。应用会重新执行启动时的探测流程并安装缺少的依赖，期间可以继续使用工作台。如果发现了新 Agent，请在完成正在进行的任务和导入后点击 **Restart app**。

重新扫描不会启用已禁用的 Agent，也不会修改手动配置。请在 `tentacles.yaml` 中配置 [ACP Agent](/zh/usage/agents/acp/)。

使用 GLM 或 CC Switch 时，请参阅 [Claude Code Provider 配置说明](/zh/usage/agents/claude-code/#通过-claude-code-使用-glm)。

## 3. 内置引导、功能指南与预装 Skill Pack

- **快速导览与功能指南：** 首次进入工作台会展示 5 步快速导览（`Threads & History`、`Ask Any Agent`、`Teleport & Summon`、`Files, Diffs & Timeline`、`Settings & Feature Guides`）。之后可随时点击顶部标题栏的 **Guides**（`⌘⇧/`）或菜单栏 **Help → Feature Guides** 查阅功能指南，或通过 **Help → Replay Quick Tour** 重播导览。首次访问 Octomate 专属设置页（`Projects`、`Habitats`、`Agents`、`Providers`、`MCP Servers`、`Skills`、`Telemetry`）时也会弹出简短提示。
- **预装 `Octomate` Skill Pack：** 桌面端会在 **Settings → Skills → Octomate** 下自动安装并随应用升级更新一套操作指引技能（即使尚未接入任何 Agent，也可直接在界面中点开阅读）：
  - `setup-habitat` — 选择并配置 `Native`、`SRT` 或 `SBX` 及执行模式（`workspace` / `hosted`）
  - `configure-provider` — 安全配置模型 Provider，或在无外部 CLI 时启用内置 `Inkling`
  - `connect-agent` — 接入 `Codex`、`Claude Code` 或 `DeepSeek`（含 hosted `SBX` 虚拟机内私有登录步骤）
  - `diagnose-environment` — 只读排查 Habitat、执行模式与配置校验问题

## 4. 桌面端专属设置：Habitats、Config 与 Telemetry

在本地桌面模式下，`Trunkline` 的 **Settings** 会额外提供仅面向本机用户的管理入口（在共享的 Tier 2 服务端上不会暴露）：

- **Habitats（`Settings → Habitats`）：** 同屏展示 `Native`、`SRT` 与 `SBX` 卡片。
  - `Native` 开箱可用，并会自动在 `~/.octomate/reh`、`~/.local/share/octomate/reh` 或 `/opt/vscodium-reh` 中探测 `VSCodium REH`（`1.143.17232+`），自动开启工作台文件浏览、全文搜索与 Git Diff 审查。
  - 点击未安装的 `SRT` 或 `SBX` 卡片上的 **Install**，即可查看分步环境检查命令（直接调用应用内置 CLI `/Applications/Octomate.app/Contents/Resources/python/bin/python3 -I -B -m octomate_cli.main`）与可复制的 `octomate.yaml` 配置示例。
- **Config（`Settings → Config`）：** 点击 **Open in Finder** 直接打开当前生效的 `config/` 目录编辑 YAML；保存后点击 **Restart app…** 确认重启本地服务使配置生效。
- **Telemetry（`Settings → Telemetry`）：** 由仅在本地桌面模式挂载的 `desktop` Tentacle 提供（服务端永不暴露）。可在界面中切换 **Off**、**Logfire**（写 Token 与可选 Base URL）或 **OpenTelemetry (OTLP/HTTP)**（Trace 端点 URL 与可选请求头），并配置服务标识及各底层库 Instrumentation 开关。非敏感配置写入 `config/observability.yaml`，凭据（`LOGFIRE_TOKEN`、`OTEL_EXPORTER_OTLP_HEADERS`）仅保存在本地 `~/.octomate/.env`（权限 `0600`），重启后生效。详见 [可观测性](/zh/get-started/operations/observability/)。

## 5. 数据目录、升级与备份

桌面端默认将所有本地数据保存在 `~/.octomate`。如需使用独立数据目录，可在启动前设置绝对路径 `OCTOMATE_DATA_ROOT`：

```sh
OCTOMATE_DATA_ROOT="$HOME/.octomate-work" /Applications/Octomate.app/Contents/MacOS/Octomate
```

| 路径 | 用途 |
|---|---|
| `config/` | 当前生效的 YAML 配置（`auth.yaml`、`tentacles.yaml`，以及按需创建的 `octomate.yaml`、`observability.yaml`、`providers.yaml`、`oauth.yaml`） |
| `.env` | 自动生成的认证 Salt 与可选本地 Telemetry 凭据（`0600`） |
| `octomate.db` | 本地 SQLite（WAL）数据库（`0600`） |
| `dependencies/` | 按需缓存的各 Agent Python 依赖轮子目录 |
| `volumes/` | 持久化 `Project Volume`、临时对话目录、依赖环境、附件与各环境隔离 `Profile` |
| `electron/` | 隔离的 Electron 会话与浏览器配置目录 |
| `logs/server.log` | 本地服务运行日志与诊断输出 |
| `app-version` | 跟踪预装 `Octomate` Skill Pack 的应用版本更新 |

### 升级桌面应用

在 Apple 芯片的 Mac 上，打开 **Settings → Config → Updates** 选择发布通道。默认通道取决于已安装的版本。选定后，应用和 CLI 会共用这一偏好，升级后也会保留。**Stable** 只接收稳定版，**RC** 还会接收候选版，**Beta** 可接收全部三类版本。

选择 **Help → Check for Updates** 查找符合条件的最新版本。从 Beta 切换到 Stable 时，如果最新稳定版比当前版本旧，应用会保留当前版本，等到有更新的稳定版再提示升级。选择 **Download** 后，应用会下载磁盘映像、核对 SHA-256 校验值，并在 Finder 中显示文件。

终端使用同一项偏好。例如，运行 `octomate app channel stable` 即可退出 Beta 通道，无需立即下载。

| 命令 | 效果 |
|---|---|
| `octomate app channel` | 显示当前通道，不访问 GitHub。 |
| `octomate app upgrade --check` | 检查当前通道，不下载。 |
| `octomate app upgrade --check --channel rc` | 临时检查候选版和稳定版，保留原先的通道设置。 |
| `octomate app upgrade --channel stable` | 保存 Stable 偏好，有更新的稳定版时下载。 |
| `octomate app upgrade` | 将符合条件的最新映像下载到 `~/Downloads` 并校验。 |

两条命令默认查找 `/Applications/Octomate.app`。如果应用安装在其他位置，可加上 `--path ~/Applications/Octomate.app` 指定路径。内置的 Python 核心服务随应用一起升级。

退出 Octomate、先按 [升级与备份](/zh/get-started/operations/upgrading/) 备份 `~/.octomate`，再用新版 `.dmg` 替换 `/Applications/Octomate.app`。下次启动时，桌面端会在持有单实例锁的前提下自动将 `octomate.db` 向前迁移至当前内置 Schema 版本（若遇到未知或更新版本的数据库，会拒绝改动并给出提示），同时自动更新预装的 `Octomate` Skill Pack。

## 6. 连接远端 Server（远程模式）

也可以通过环境变量 `OCTOMATE_DESKTOP_URL` 指定 HTTPS（或 Loopback HTTP）地址，将 macOS 桌面应用直接作为已有 Tier 2 服务器的原生客户端窗口打开，而不启动本地服务：

```sh
OCTOMATE_DESKTOP_URL="https://octomate.example.com" /Applications/Octomate.app/Contents/MacOS/Octomate
```

远程模式下会跳过本地服务初始化，并自动隐藏仅限本机的 **Config** 与 **Telemetry** 设置页。

## 下一步

- 需要 7×24 远程访问、团队共享或接入 IM 渠道（`Slack`、`Lark`、`Discord`、`NapCat`）？请参阅 [部署分层](/zh/get-started/deployment-tiers/)，或选择 [macOS 服务端](/zh/get-started/deploy/macos/)、[Linux](/zh/get-started/deploy/linux/)、[Docker](/zh/get-started/deploy/docker/)。
- 希望在终端持续采集本机 CLI 会话或手动批量导入历史对话？请参阅 [接入本地 Agent](/zh/get-started/clients/)。
