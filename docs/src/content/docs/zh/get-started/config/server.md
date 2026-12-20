---
title: Server 与路径
description: Config Home 解析顺序、六份 YAML 配置文件、YAML 与环境变量优先级、数据库路径、认证 Salt、OAuth 密钥与命名 Habitat 配置。
---

**Config Home** 是存放服务端 YAML 配置文件的目录。所有部署文档均设置 `OCTOMATE_HOME=<installation>/config`，确保 Server 与维护命令读取同一份配置。

## Config Home 解析顺序

Octomate 只选用**一个**配置目录，不会合并多个目录：

| 优先级 | 目录 | 生效条件 |
|---|---|---|
| 1 | `$OCTOMATE_HOME` | 环境变量已设置且非空（支持展开 `~`，即使目录为空或不存在也按此路径使用） |
| 2 | `./.octomate/config/` | 目录中包含下方六个配置文件中的至少一个 |
| 3 | `~/.octomate/config/` | 兜底默认路径 |

空的 `OCTOMATE_HOME` 视为未设置。持久化工作数据（`.octomate/volumes/` 与下载文件）始终跟随 Server 的当前工作目录，不随 `OCTOMATE_HOME` 移动。

## 六份 YAML 配置文件

| 文件 | 顶层键 | 用途 |
|---|---|---|
| `octomate.yaml` | `host`、`port`、`db_url`、`habitats`、`attachments`、`artifacts` | 监听地址、数据库兜底、命名 `Habitat` 池、附件采集与 Artifact 视图配置 |
| `tentacles.yaml` | `tentacles` | [Agent、Channel 与 MCP Connector 注册表](/zh/get-started/config/tentacles/) |
| `auth.yaml` | `auth` | 登录 Salt、Session Cookie、API Token 与 OAuth Issuer |
| `providers.yaml` | `providers` | [Inkling](/zh/usage/agents/inkling/) 使用的模型 Provider 凭据 |
| `observability.yaml` | `logging`、`logfire` | [日志级别与 Logfire 追踪](/zh/get-started/operations/observability/) |
| `oauth.yaml` | `oauth` | Profile 绑定与加密存储的 OAuth 凭据 |

内置注释模板位于 `octomate/config/defaults/`。顶层键按整块覆盖，子字段保留同级默认值。修改配置不支持热重载，需重启 Octomate 生效。

## 优先级与 Secret 管理

优先级从高到低：

1. Python 代码中直接传入的参数（仅用于测试）。
2. 进程环境变量（`OCTOMATE__` 前缀，嵌套层级以 `__` 分隔）。
3. `OCTOMATE_HOME` 下的 YAML 文件。
4. Server **工作目录**下的 `.env` 文件。
5. 字段默认值。

```dotenv
OCTOMATE__TENTACLES__SLACK__BOT_TOKEN=xoxb-...
OCTOMATE__TENTACLES__SLACK__APP_TOKEN=xapp-...
OCTOMATE__OAUTH__ENCRYPTION_KEY=...
OCTOMATE__AUTH__ACCESS_TOKEN_SALT=...
```

:::caution[YAML 优先级高于 `.env`]
YAML 中残留的键值会覆盖 `.env`。将凭据移入 `.env` 时，请删除 YAML 中的占位符（如 `FILL_IN_...`），否则占位符会静默生效。YAML 不会展开 `$VARIABLE`。
:::

## 数据库路径（`OCTOMATE_DB_URL`）

`OCTOMATE_DB_URL`（注意 `DB` 前为**单下划线**）独立解析，方便 `Alembic` 在不加载完整部署配置时执行 Migration：

1. 环境变量 `OCTOMATE_DB_URL`
2. `octomate.yaml` 中的 `db_url:`
3. `.env`
4. 默认值：`sqlite+aiosqlite:///.octomate/octomate.db`

正式部署请始终使用绝对路径（Unix 绝对路径为四条斜杠：`sqlite+aiosqlite:////srv/octomate/octomate.db`）。

## 监听地址、认证 Salt 与 OAuth

在 `config/octomate.yaml` 中保持本机 Loopback 监听：

```yaml
host: 127.0.0.1
port: 8000
```

浏览器登录、注册邀请和 API Key 需要三组独立随机 Salt（可用 `openssl rand -base64 32` 分别生成）：`OCTOMATE__AUTH__ACCESS_TOKEN_SALT`、`OCTOMATE__AUTH__REFRESH_TOKEN_SALT`、`OCTOMATE__AUTH__API_KEY_SALT`（或对应 `auth.*` 字段）。请妥善备份，切勿随意更换。本机 HTTP 调试设 `auth.cookie_secure: false`，接入 HTTPS 后改为 `true`。

需要 Profile 绑定或 OAuth MCP Connector 时，配置 `config/oauth.yaml`：

```yaml
oauth:
  callback_base_uri: https://octomate.example.com   # 仅保留 Origin，不带路径
  authorization_lifetime: PT10M
```

通过 `openssl rand -base64 32 | tr '+/' '-_'` 生成 32 字节 URL-safe Base64 密钥填入 `oauth.encryption_key`（或 `OCTOMATE__OAUTH__ENCRYPTION_KEY`），保留 Base64 填充并随数据库一同备份。

## 命名 `Habitat`（`habitats:`）

每个 `Agent Tentacle` 通过 `habitat: <name>` 选择执行环境（默认为 `native`）；选择同一名称的 Agent 共享每位用户的运行时池。在 `config/octomate.yaml` 中声明：

```yaml
habitats:
  native:
    provider: native
    reh_dir: /opt/vscodium-reh   # VSCodium REH 1.143.17232+，用于 Trunkline 远程文件浏览
  srt:
    provider: srt
    reh_dir: /opt/vscodium-reh
    denied_domains: []
  sbx:
    provider: sbx
    image: ghcr.io/example/octomate-sandbox@sha256:...
    cpus: 2
    memory_mib: 2048
    idle_timeout: 300
```

启用受管 `SRT` 或 `SBX` Habitat 前，先通过 CLI 校验宿主机前提条件：

```sh
octomate habitat setup srt --check    # 仅支持 macOS；检查 Node.js 与 @anthropic-ai/sandbox-runtime
octomate habitat setup sbx            # 校验 SBX 0.51.0 并强制要求关闭 ssh.agentForwardingEnabled
```

- **`SBX` 挂载与遥测**：在 `SBX` 客户机内部，用户存储挂载在 `/volumes` 下，挂载卷外的文件在重建 VM 后不保留。`SBX` 强制要求关闭 `ssh.agentForwardingEnabled` 防止宿主机 SSH 身份跨用户泄漏；设置 `SBX_NO_TELEMETRY=1` 可关闭 Docker SBX CLI 统计。
- **附件传输限制与 Artifact 视图**：可在 `octomate.yaml` 中配置 `attachments.max_file_size`、`attachments.max_message_size`、`attachments.max_http_body_size`、`attachments.max_files_per_message` 以及 `artifacts.viewer_origin`。本地客户端的额外附件上传（`upload_provider_files`、`upload_html_snapshots`）由本机用户级 CLI 配置（`~/.config/octomate/config.toml` 的 `[attachments]`）显式授权。

## 只读校验配置

在不打开数据库、不启动任何 Tentacle 的前提下核对目标数据库路径并校验全部 YAML 配置：

```sh
cd "$OCTOMATE_INSTALL_ROOT"
printf '%s\n' "$OCTOMATE_DB_URL"
"$OCTOMATE_INSTALL_ROOT/app/.venv/bin/python" -m octomate_cli.deployment check
```

所有配置字段的完整类型与默认值请参阅 [API 参考 → Configuration](/zh/api/config/)。
