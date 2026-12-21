---
title: Linux
description: 在 Linux 主机上使用 systemd --user 运行 Octomate 服务。
---

Linux 与 macOS 共用同一套初始化向导，并以 **`systemd --user` 用户服务**形式运行在持有 Agent 登录态的普通账号下，不需要桌面图形会话。

:::note[验证状态说明]
目前仅 macOS 完成了真实 Agent 的端到端验证。Linux 初始化流程已有自动化测试覆盖；投入无人值守运行前，请先在目标主机上实测所选 Agent 与 Channel。
:::

## 1. 初始化安装目录

先满足 [环境要求](/zh/get-started/deploy/requirements/)（如需 `Trunkline`，需安装 `Node.js` 与 `pnpm`），并以服务账号（不要使用 `sudo`）登录目标 Agent：

```sh
uv tool install octomate-cli
octomate service init --prepare --target systemd
```

在 Linux 上 `systemd` 是默认目标。向导会拉取所选 Release、生成六份 YAML 配置并校验结构，同时生成 `control/octomate.service` 草稿，但不会安装 Unit、启动服务或创建数据库。

如需从本地开发检出提前试用未发布的改动：

```sh
uv run --no-sync octomate service init --prepare --target systemd --source "$PWD"
```

安装目录必须位于源码目录之外。若宿主机没有 `systemd`，可传 `--target manual` 并参考 [手动部署](/zh/get-started/deploy/manual/)。

## 2. 检查配置

在新终端中导出安装路径：

```sh
export OCTOMATE_INSTALL_ROOT="$HOME/.local/share/octomate-server"
export OCTOMATE_HOME="$OCTOMATE_INSTALL_ROOT/config"
export OCTOMATE_DB_URL="sqlite+aiosqlite:///$OCTOMATE_INSTALL_ROOT/octomate.db"
cd "$OCTOMATE_INSTALL_ROOT"
```

对照 `CONFIGURATION.md`、[Server 与路径](/zh/get-started/config/server/) 与 [Tentacles 配置](/zh/get-started/config/tentacles/) 逐项核对。首次本机 HTTP 调试保持 `host: 127.0.0.1` 并设置 `auth.cookie_secure: false`，接入 HTTPS 后恢复为 `true`。

`systemd --user` 服务不会继承交互式 Shell 的环境变量；如需通过环境变量提供 Secret，请一并检查 `control/octomate.service` 中的 `Environment=` 配置。

复核已保存的配置（不改写文件）：

```sh
octomate service init --prepare --target systemd --root "$OCTOMATE_INSTALL_ROOT"
```

## 3. 完成首次前台运行

按顺序执行 [手动部署](/zh/get-started/deploy/manual/) 中的共享步骤：

1. [校验配置并初始化数据库](/zh/get-started/deploy/manual/#5-校验配置并初始化数据库)。
2. [构建 Trunkline](/zh/get-started/deploy/manual/#6-构建-trunkline) 并添加带 `static_dir` 的 `type: trunkline` 配置块。
3. [运行与验证](/zh/get-started/deploy/manual/#7-运行与验证)，随后[注册首个账号](/zh/get-started/operations/accounts/#注册首个账号)。
4. 在 `Trunkline` 中发送测试消息并确认 Agent 正常回复。

无桌面环境的 Linux Server 登录 `Codex` 时，请使用设备码流程（`codex login --device-auth`）。

## 4. 安装 systemd 用户服务

按 `Ctrl+C` 停止前台进程，核对 `control/octomate.service`，并确认 `~/.config/systemd/user/octomate.service` 未被其他安装占用：

```sh
mkdir -p "$HOME/.config/systemd/user"
cp -n "$OCTOMATE_INSTALL_ROOT/control/octomate.service" \
  "$HOME/.config/systemd/user/octomate.service"
systemctl --user daemon-reload
systemctl --user enable --now octomate.service
systemctl --user status octomate.service
```

启用 lingering 以支持开机自启及退出 SSH 后持续运行：

```sh
loginctl enable-linger "$USER"
```

:::note[桌面 Keyring 与 Lingering]
部分发行版启用 lingering 需要管理员权限。开启 lingering 可以让服务在无登录会话时持续运行，但**不会**自动解锁桌面 Keyring；无人值守主机建议使用文件存储凭据或显式服务环境变量。
:::

## 5. 日常运维命令

| 操作 | 命令 |
|---|---|
| 查看状态 | `systemctl --user status octomate.service` |
| 跟踪日志 | `journalctl --user -u octomate.service -f` |
| 重启服务 | `systemctl --user restart octomate.service` |
| 停止服务 | `systemctl --user stop octomate.service` |
| 禁用自启 | `systemctl --user disable --now octomate.service` |

CLI 的 `service start` / `stop` / `restart` / `upgrade` 子命令仅管理 macOS `LaunchAgent`。Linux 环境请直接使用 `systemctl --user`，升级与备份流程见 [升级与备份](/zh/get-started/operations/upgrading/)。完成后可继续阅读 [接入本地 Agent](/zh/get-started/clients/) 与 [Tailscale 网络配置](/zh/get-started/operations/networking/#tailscale-serve)。
