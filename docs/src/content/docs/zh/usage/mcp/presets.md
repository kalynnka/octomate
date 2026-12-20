---
title: Presets 与 YAML
description: 通过 octomate mcp preset 或手动 YAML 配置内置 GitHub MCP OAuth Preset，并引导用户在 Trunkline 或对话中完成个人账号授权。
---

`octomate-cli` 目前内置 **GitHub** OAuth Preset（在 `octomate service init --prepare` 向导中同样提供）。内置模板（`cli/octomate_cli/presets/github.yaml`）已预填 GitHub 的 OAuth 端点、Scope 以及 Device Code 与 Browser 双授权流：

| Preset 变体 | CLI 参数 | 端点地址 | 提供工具 |
|---|---|---|---|
| GitHub（标准） | *（默认）* | `https://api.githubcopilot.com/mcp/` | GitHub 远端 MCP 默认完整工具集 |
| GitHub（只读） | `--read-only` | `https://api.githubcopilot.com/mcp/readonly` | 上述工具集的只读子集 |

其他服务商可直接使用内置的 `oauth`、`bearer` 或 `bare` MCP Tentacle 类型配置（见 [MCP Connectors](/zh/usage/mcp/)）。

## 1. 注册 GitHub OAuth App

在 GitHub Developer Settings 新建一个 OAuth App：

1. 勾选启用 **Device Flow**（这样用户即使在聊天窗口也能通过设备码完成授权）。
2. 将 Authorization callback URL 填为 `<你的 Octomate Origin>/oauth/github/callback`（若下方自定义了 Tentacle ID，请同步替换路径中的 `github`）。
3. 记下 **Client ID** 并生成 **Client Secret**。

回调 Origin 须与 `oauth.callback_base_uri` 一致，且能被发起授权的浏览器访问（私有 Tailnet 地址即可）。OAuth App 归属服务端部署，后续每位用户各自授权自己的 GitHub 账号。

## 2. 生成 YAML 配置块

在已安装 `octomate-cli` 的服务端主机上执行：

```sh
export OCTOMATE_HOME="/absolute/path/to/your/config"
octomate mcp preset github --client-id '<your-oauth-app-client-id>'
```

- 省略 `--client-id` 时 CLI 会交互式提示输入。
- `octomate mcp preset` 会将配置写入 `$OCTOMATE_HOME/tentacles.yaml`，拒绝覆盖已有同名 ID，且重写 YAML 时不保留原注释。
- 如需先预览再手动合并，可加 `--output /tmp/review-tentacles.yaml`（Preset 会直接展开为标准 Tentacle 配置，YAML 中没有 `preset:` 字段）。
- 如需单独配置一个只读 Offering：

```sh
octomate mcp preset github --client-id '<your-oauth-app-client-id>' \
  --name github_readonly --read-only
```

对应的 Secret 环境变量变为 `OCTOMATE__TENTACLES__GITHUB_READONLY__CLIENT_SECRET`，回调路径为 `/oauth/github_readonly/callback`。已有用户安装后请保持 ID 稳定。

:::note[只读端点不缩减 OAuth Scope]
`--read-only` 仅指向 GitHub 的只读 MCP 端点，Preset 申请的 OAuth Scope 列表仍包含常规读写 Scope，授权前请仔细核对授权页面。
:::

## 3. 配置 Secret 并重启服务

1. 通过服务端环境变量提供 `OCTOMATE__TENTACLES__GITHUB__CLIENT_SECRET`（或写入 YAML 的 `client_secret:`；若写在 `.env` 中，请删掉 YAML 里的占位符）。
2. 确认已配置 `oauth.callback_base_uri` 与 `oauth.encryption_key`（见 [Server 与路径](/zh/get-started/config/server/)）。
3. 执行[只读配置校验](/zh/get-started/config/server/#只读校验配置)并重启 Octomate。

<details>
<summary>标准 GitHub Preset 等价手工 YAML</summary>

```yaml
tentacles:
  github:
    type: oauth
    url: https://api.githubcopilot.com/mcp/
    client_id: your-oauth-app-client-id
    scopes:
      - repo
      - read:org
      - read:user
      - user:email
      - write:packages
      - project
      - gist
      - notifications
      - workflow
    scope_separator: ","
    invalid_credentials_errors: [invalid_grant, invalid_client, bad_refresh_token, incorrect_client_credentials]
    flows:
      - type: device
        device_authorization_endpoint: https://github.com/login/device/code
        token_endpoint: https://github.com/login/oauth/access_token
      - type: authorization_code
        authorization_endpoint: https://github.com/login/oauth/authorize
        token_endpoint: https://github.com/login/oauth/access_token
        token_endpoint_auth_method: client_secret_post
```

</details>

## 4. 个人账号接入与验证

生成 Offering 不会自动登录任何人的 GitHub。每位用户按 [Trunkline 与对话管理](/zh/usage/mcp/manage/) 在 **Trunkline**（`MCP → Tentacles → Install`）或**聊天对话**中为自己安装一个个人 Namespace（如 `github_work`）并完成授权，最后用只读提问验证：

> 用我的 `github_work` 连接，列出 `<owner>/<repo>` 里所有未关闭的 Issue。
