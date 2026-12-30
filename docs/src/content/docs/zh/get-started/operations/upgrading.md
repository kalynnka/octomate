---
title: 升级与备份
description: 安全备份 SQLite 与核心密钥、在副本上演练 Alembic Migration，以及升级 CLI 与服务端的标准流程。
---

运维 CLI 与服务端分别独立升级：

| 命令 | 升级对象 | 不影响 |
|---|---|---|
| `octomate upgrade` | 独立安装的 `octomate-cli`（`uv tool upgrade`） | Server、服务端 `.venv` 与数据库 |
| `octomate service upgrade` | macOS 托管 GUI 服务（Release、依赖、数据库） | 独立 CLI |
| `octomate app upgrade` | 下载并校验 [Mac 应用及内置核心服务](/zh/get-started/deploy/desktop/#升级桌面应用)，由用户手动安装 | 运行中的应用、托管服务和数据库 |

Transcript WebSocket 握手时会协商协议版本，因此客户端与服务端的版本号不必完全一致。

## 备份清单

1. **一致性 SQLite 快照** — 切勿直接 `cp` 正在使用的 `.db` 文件（容易丢失 WAL 中的事务）。请使用 SQLite 官方备份命令：

   ```sh
   sqlite3 "$OCTOMATE_INSTALL_ROOT/octomate.db" \
     ".backup '$OCTOMATE_INSTALL_ROOT/backups/octomate-$(date +%F).sqlite3'"
   ```

2. **Config Home 与不可再生密钥** — 包括 YAML、服务环境变量与 `.env`。务必保留三组 `auth` Salt（丢失会导致全部 Session 与 API Key 失效）以及 `oauth.encryption_key`（缺少它无法解密已保存的 OAuth 授权）。
3. **`.octomate/volumes/`** — 存放用户的 `Project Volume`、临时对话 `tree` 目录、`environments/`、`attachments/` 与按 Provider 隔离的 `profiles/`；备份前先等待活跃 Agent 任务收敛。

## 安全执行 Alembic Migration
`octomate service serve`、`start` 与 `restart` **不会**自动执行数据库 Migration。

1. 先用[只读配置校验](/zh/get-started/config/server/#只读校验配置)确认 `OCTOMATE_DB_URL`。
2. 先在备份**副本**上演练（显式将 `OCTOMATE_DB_URL` 指向副本），再检查 `PRAGMA integrity_check;` 与 `PRAGMA foreign_key_check;`。
3. 演练通过后再迁移真实数据库：

```sh
cd "$OCTOMATE_INSTALL_ROOT"
export OCTOMATE_HOME="$OCTOMATE_INSTALL_ROOT/config"
export OCTOMATE_DB_URL="sqlite+aiosqlite:///$OCTOMATE_INSTALL_ROOT/octomate.db"
"$OCTOMATE_INSTALL_ROOT/app/.venv/bin/alembic" \
  -c "$OCTOMATE_INSTALL_ROOT/app/octomate/migrations/alembic.ini" upgrade head
```

## macOS 托管升级

先运行 `octomate service upgrade --check`，比较托管服务源码目录中的版本与 GitHub 上最新的稳定版。检查时不会停止服务或打开数据库。实际升级前还会检查 Git 历史。

务必从**独立 CLI** 运行 `octomate service upgrade`（不要调用 `app/.venv` 中的版本），它会自动完成：

1. 校验 plist、配置与数据库路径（若源码目录存在未提交修改会拒绝执行）。
2. 解析最新稳定 `octomate-vX.Y.Z` Tag（拒绝降级或分叉历史）。
3. 停止服务并等待最多 30 秒，确保旧进程组与端口完全释放。
4. 在 `backups/` 下生成一致性数据库快照。
5. 切换 Release Tag 并同步锁定依赖。
6. 在快照副本上演练待执行 Migration（校验完整性与外键约束），通过后再迁移真实数据库。
7. 重新启动服务并校验受保护路由。

若本机托管前端，将静态托管配置改为 `type: web`，保持 API Channel ID 不变。在 `$OCTOMATE_INSTALL_ROOT/app/app` 中重新构建 Octomate 应用，并将 `static_dir` 指向其中的 `dist/` 目录。

## 手动 / Linux / Docker 升级

1. 停止服务（`systemctl --user stop octomate.service` 或 `docker compose stop octomate`）。
2. 生成一致性数据库快照，并备份 `config/` 与密钥（Docker 环境同时备份 `state/` 与 `agent-home/`）。
3. 拉取并切换新 `octomate-vX.Y.Z` Tag，同步依赖（`uv sync --locked --no-default-groups --extra all` 或按需 `--extra <name>`，Docker 使用 `docker compose build`）。
4. 在备份副本上演练 Migration，通过后再对真实数据库执行 `alembic upgrade head`。
5. 重新构建 `Trunkline`、重启服务，并验证登录、历史记录与一次真实 Agent 对话。
