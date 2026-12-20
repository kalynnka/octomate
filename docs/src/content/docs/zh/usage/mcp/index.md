---
title: MCP Connectors
description: 通过内置 Connector 类型、CLI Preset 或 Trunkline 自定义端点接入外部远程 MCP 服务，并按用户隔离授权。
---

MCP Connectors 让你在 Octomate 中**一次完成**外部工具服务（`GitHub`、`Linear`、`Slack`、`Lark` 或任意 Streamable HTTP MCP 端点）的接入与授权，然后通过 [MCP Proxy](/zh/usage/workflows/mcp-proxy/) 在所有受支持的本地和远端 Agent 间共享。

## 归属与信任边界

- **按账号独立安装：** 运维在 `tentacles.yaml` 中启用 MCP Tentacle 仅代表提供可安装选项；每位用户仍需将其安装到自己的账号下（例如 `github` 或带可选域前缀的 `work/github`，无自动前缀）并独立完成 OAuth 授权。
- **多账号多 Namespace：** 同一个服务可以不同 Namespace（如 `work/github`、`oss/github`）安装多份，互不干扰，且安装后支持随时在线重命名。

:::caution[仅在完全信任的实例上授权个人账号]
Bearer Token 与 OAuth 凭据在数据库中加密存储，但服务端运维同时掌握数据库与 `oauth.encryption_key`。请仅在自己托管或完全信任的 Octomate 实例上绑定个人 OAuth 账号。
:::

## 内置 Connector 类型

在 `config/tentacles.yaml` 的 `tentacles:` 下声明全局可安装服务：

| `type` | 适用目标 | 所需配置 |
|---|---|---|
| `bare` | 无需认证或使用共享部署 Token 的 MCP 服务 | `url`（可选 `token`） |
| `oauth_discovery` | 支持 OAuth 元数据发现与动态注册/客户端元数据的 MCP 服务 | `url` + 服务端 `oauth.encryption_key` 与 `oauth.callback_base_uri` |
| `oauth` | 需提前注册 OAuth 应用的 MCP 服务 | `url`、`client_id`、`client_secret`、`scopes` 与 `flows` |
| `slack` / `lark`（`mcp: true`） | 以已绑定用户身份调用平台 MCP 工具 | Channel 块开启 `mcp: true` 并配置 `oauth:` |

```yaml
tentacles:
  internal_tools:
    type: bare
    url: https://tools.example.com/mcp
  linear:
    type: oauth_discovery
    url: https://mcp.linear.app/mcp
```

## 下一步

- [Presets 与 YAML 配置](/zh/usage/mcp/presets/) — 使用 CLI 或 YAML 配置内置 `GitHub` OAuth Preset。
- [通过 Trunkline 或聊天管理](/zh/usage/mcp/manage/) — 免重启安装服务、添加自定义 HTTPS 端点并完成 OAuth 授权。
- [MCP Proxy](/zh/usage/workflows/mcp-proxy/) — 在 `Claude Code`、`Codex` 与 `Inkling` 中使用已接入的工具。
