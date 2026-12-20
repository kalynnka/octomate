---
title: 网络配置
description: 基于 Tailscale Serve 或私有 HTTPS 反向代理的访问架构、WebSocket 透传要求与 OAuth 回调配置。
---

建议先在 `127.0.0.1:8000` 跑通账号与本地客户端，再配置跨设备的私有网络访问。

:::caution[请勿直接暴露至公网]
即使启用了登录认证与 API Key，也不建议将 Octomate 直接暴露在公网。请始终监听本机 Loopback，并通过 `Tailscale`、私有内网或 SSH 隧道从其他设备访问。
:::

## 连接拓扑

```mermaid
flowchart LR
    Native["本地 Agent + Tailer"] -->|HTTPS + WebSocket| Origin["私有 HTTPS Origin"]
    Browser["Trunkline 浏览器"] -->|HTTPS + WebSocket| Origin
    Origin -->|Loopback HTTP| Server["Octomate Server"]
    Server -->|出站长连接| Platforms["Slack · Lark · Discord"]
    Server -->|Provider API| Models["Harness 与模型服务"]
```

各聊天 Channel 均采用**出站长连接**（`Slack` Socket Mode、`Lark` 长连接、`Discord` Gateway），本身不需要公网入站地址。只有你的浏览器、远程本地客户端以及 OAuth 浏览器回调需要可访问的 HTTPS Origin。

## Tailscale Serve
[Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve) 可以为本机 Loopback 服务分配仅在 Tailnet 内可达的私有 HTTPS 地址（请**不要**使用会公网暴露的 Tailscale Funnel）：

```sh
tailscale serve --bg http://127.0.0.1:8000
```

在 `config/auth.yaml` 中将 `auth.cookie_secure` 设为 `true` 并把 `auth.oauth_issuer_url` 指向该 HTTPS Origin，重启 Octomate；随后将 `Trunkline`、`octomate configure --url` 与 `oauth.callback_base_uri` 指向同一 Origin。

## 自建私有 HTTPS 反向代理（Caddy / Nginx）

保持 Octomate 监听 `127.0.0.1:8000`，确保反向代理在**同一个 Origin** 下完整转发以下路径：

| 路径 | 代理要求 |
|---|---|
| `/` | `Trunkline` 静态文件与前端 SPA 路由 |
| `/api/...` | 透传 Cookie 及写请求的 `X-Octomate-Request` Header |
| `/api/trunkline/live` | 长连接 WebSocket 升级（实时 Thread 推送） |
| `/hooks/<runtime>` | 带鉴权的 `POST` 请求 |
| `/hooks/<runtime>/stream` | 长连接 WebSocket 升级（Transcript Tailer 流） |
| `/mcp` | Streamable HTTP，透传 `Authorization` 与 `X-Octomate-*` Header |
| `/.well-known/oauth-*` | OAuth 元数据与受保护资源发现（`octomate login` 与 MCP OAuth 必需） |
| `/oauth/...` | 完整保留授权、Token、吊销与第三方回调路径及 Query String |

请调高 WebSocket 路径的读写空闲超时；超时过短会表现为连接正常但回复流中途停止。若宿主机配置了出站代理（`HTTPS_PROXY`），务必通过 `NO_PROXY` 排除 Loopback 地址。

## OAuth 回调地址

将 `oauth.callback_base_uri` 设为授权浏览器实际访问的 Origin（不带路径），并在各第三方平台逐字登记 `<origin>/oauth/<tentacle-id>/callback`。只要发起授权的浏览器位于 Tailnet 内且目标平台允许该 Redirect URI，即可使用私有地址完成 OAuth。

## 远程接入核验

1. 通过最终 HTTPS Origin 登录 `Trunkline` 并刷新页面，确认会话保持有效。
2. 对该 Origin 重新执行[匿名 HTTP 检查](/zh/get-started/deploy/manual/#7-运行与验证)（受保护路由均返回 `401`）。
3. 在远程设备执行 `octomate configure --url ...`、`octomate login` 并重装 MCP，发送一条本地提示词，确认完整回复流入 `Trunkline` 且 `gateway_inspect` 调用成功。
