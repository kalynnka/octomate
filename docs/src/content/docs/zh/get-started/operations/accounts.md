---
title: 账号与 Token
description: 通过邀请链接注册账号、签发分权 API Key、绑定各聊天平台 Profile 及凭据轮换与找回。
---

Octomate 将三类凭据严格区分：

- **Octomate 账号** — 归属你绑定的各 Channel Profile、跨端历史记录、个人 API Key 以及已授权的 MCP Connector。
- **Agent 登录态** — 供服务端账号下的 `Claude Code`、`Codex` 或 `DeepSeek Harness` 访问对应模型 Provider。
- **Bot Token** — 连接 `Slack`、`Lark`、`Discord`、`NapCat` 等聊天平台的机器人凭据，归属于服务端部署而非个人。

## 注册首个账号
账号注册采用邀请制。在已初始化并启动服务的安装根目录下执行：

```sh
cd "$OCTOMATE_INSTALL_ROOT"
export OCTOMATE_HOME="$OCTOMATE_INSTALL_ROOT/config"
export OCTOMATE_DB_URL="sqlite+aiosqlite:///$OCTOMATE_INSTALL_ROOT/octomate.db"
"$OCTOMATE_INSTALL_ROOT/app/.venv/bin/octomate" service invite --url http://127.0.0.1:8000
```

在浏览器打开输出的链接完成注册。邀请 Token 位于 URL Fragment 中（不会进入 HTTP 请求日志），数据库仅存哈希，单次有效且 7 天后过期。密码长度需为 11–1024 位，且包含大写字母、小写字母、数字和非空白符号。

## 客户端 OAuth 授权

推荐使用内置 **OAuth**（无需手动复制长期 API Key）为 `octomate-cli`、原生 Agent MCP 与配套桌面客户端授权。在 `config/auth.yaml` 中配置公开访问的 Server Origin：

```yaml
auth:
  oauth_issuer_url: https://octomate.example.com
  # oauth_ui_url: https://app.example.com   # 仅当 Trunkline 部署在独立域名时填写
```

随后在本机通过浏览器授权登录：

```sh
octomate configure --url https://octomate.example.com
octomate login          # 授权 hooks 与 acp Scope
octomate login --ssh    # 可选：为 Habitat SSH 单独授权 habitat:ssh
```

各原生 Agent 的 MCP 入口（`octomate <runtime> mcp install`）默认同样走 OAuth，由对应 Harness 独立管理并自动刷新 `mcp` Scope 凭据。授权记录默认保持 30 天空闲有效（每次刷新自动续期），可随时用 `octomate logout`（或 `octomate logout --ssh`）吊销。

## 签发客户端 Token

在无浏览器环境（如 CI / 无头主机）或未启用 `oauth_issuer_url` 时，可登录 `Trunkline`，打开 **Account** 页面按需签发带 Scope 的 API Key：

| Scope | 权限范围 |
|---|---|
| `hooks` | `/hooks/<runtime>` 与 Transcript WebSocket 流 |
| `mcp` | `/mcp`（Octomate MCP 工具与 MCP Proxy 服务） |
| `acp` | 通过 [ACP](/zh/usage/agents/acp/) 运行原生 Agent |

API Key 仅展示一次，在吊销或过期前持续有效。在客户端机器保存：

```sh
octomate configure --url https://octomate.example.com --token '<api-token>'
```

安装 MCP 时需显式追加 `--api-key`（或在 `cli.toml` 中设置 `mcp_auth = "apikey"`）。对应的账号接口（`POST /api/auth/api-keys`、`GET /api/auth/api-keys`、`DELETE /api/auth/api-keys/{id}`）使用浏览器 Session Cookie 鉴权，写请求需携带 `X-Octomate-Request: 1`。

## 绑定聊天平台 Profile

首次在 `Slack`、`Lark` 或 `Discord` 向机器人发消息时，Octomate 会创建一个未归属的 **Visitor Profile**。将其绑定到你的 Octomate 账号后，即可跨 Channel 使用 `Gateway` 路由、统一 `History` 检索和个人已授权的 `MCP` Connector：

- **在聊天中发起绑定：** 直接让 Agent 绑定你的 Profile（调用 `oauth_link_profile`）。Octomate 会向该平台的私聊（DM）发送一次性绑定链接（绝不发到群聊），打开登录确认即可。
- **在 Trunkline 中发起绑定：** 打开 **Profile** 页面，通过平台 OAuth 绑定 `Slack` 或 `Discord`（需在对应 Channel 配置 `oauth` 块；`Lark` 仅支持在聊天中发起绑定）。

两种方式都要求先配置 `auth` 与 `oauth.callback_base_uri`。`Trunkline` 本身即当前登录账号，无需绑定。

## 轮换、找回与排查

- **OAuth 授权过期或设备遗失：** 在目标机器执行 `octomate logout`（或 `octomate logout --ssh`），或在 **Account** 中吊销对应授权后重新 `octomate login`。
- **API Key 泄露：** 在 **Account** 吊销旧 Key、签发新 Key，重新运行 `octomate configure --token ...` 并重装各 Agent 的 `--api-key` MCP 配置（Hooks 会自动读取新 Token）。
- **修改密码：** 会令所有浏览器 Session 失效，不影响已有 API Key。
- **忘记密码：** 在服务端安装目录执行本地重置：

  ```sh
  "$OCTOMATE_INSTALL_ROOT/app/.venv/bin/octomate" service user reset-password --username alice
  ```

- **认证 Salt：** 更换 `access_token_salt`、`refresh_token_salt` 或 `api_key_salt` 会使对应哈希签发的所有 Session 或 API Key 全部失效，备份与升级时务必保持不变。
- **HTTP 下登录循环：** 明文 Loopback HTTP 需设置 `auth.cookie_secure: false`（HTTPS 下设为 `true`）。Session Cookie 限定在 `/api`、`HttpOnly`、`SameSite=Strict`，Access Token 有效期 15 分钟、Session 15 天，浏览器写操作要求同源并携带 `X-Octomate-Request: 1`。
