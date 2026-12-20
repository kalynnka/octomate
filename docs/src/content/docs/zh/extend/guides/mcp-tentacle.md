---
title: 开发 MCP Connector
description: 何时只需 YAML 声明、何时需要编写自定义 McpTentacle 或 Channel + MCP 双栖 Tentacle。
---

绝大多数远程 MCP 服务**完全不需要写 Python 代码**。只需在 `tentacles.yaml` 中声明 `bare`、`oauth` 或 `oauth_discovery` 配置段，`build_mcp` 就会自动构造可供用户安装与授权的 `McpTentacle`。见 [Presets 与 YAML 配置](/zh/usage/mcp/presets/) 与 [MCP Proxy](/zh/usage/workflows/mcp-proxy/)。

只有在通用声明无法表达连接器行为时才需要编写自定义 `McpTentacle` —— 例如 Slack 连接器需要确保工具以当前聊天用户的身份执行，并随工具目录附带专属使用说明。

## 1. 选择基类

`McpTentacle` 本质上是一个声明式描述对象，提供以下核心属性：

- `auth_kind`：`"bare"` 或 `"oauth"`。
- `token`：可选的运维侧凭据（用于 `bare` 连接器）。
- `label`：在 `Trunkline` 与聊天提示中展示的名称。
- `upstream`：上游 MCP 服务地址。
- `instructions`：随工具目录一并提供给模型的说明文本。
- `serving`：该连接器当前是否作为可用能力对外提供。

`octomate/tentacles/mcp.py` 内置了两个具体基类：

| 基类 | 凭据模型 | 适用场景 |
|---|---|---|
| `BareMcpTentacle` | 单一运维 Token | 内部共享或只读服务，不需要按人授权 |
| `OAuthMcpTentacle` | 由 `OAuthManager` 托管的按人 OAuth 授权 | 必须以具体已认证用户身份调用的外部服务 |

## 2. 实现自定义 `OAuthMcpTentacle`

```python
class MyServiceTentacle(OAuthMcpTentacle):
    """My Service's MCP server, acting as the person who connected it."""

    label = "My Service"
    upstream = "https://mcp.myservice.example/mcp"
    instructions = "Tools act as the connected person. Resource IDs use ..."

    def __init__(self, id: str, octomate: Octomate, *, config: MyServiceConfig) -> None:
        super().__init__(id=id, octomate=octomate)
        octomate.oauth.register(
            OAuthConnector(
                id=id,
                mcp_url=self.upstream,
                flows=[AuthorizationCodeFlow(...)],
                callback_transport=DirectHttpOAuthCallbackTransport(
                    config.callback_base_uri
                ),
            )
        )

    @property
    def serving(self) -> bool:
        return self.config.mcp
```

`OAuthManager` 会使用注册进去的 `OAuthConnector` 发起浏览器授权、接收回调、持久化按人隔离的 Token，并在调用上游前透明刷新。

### 关联渠道身份（`resolve_profile`）

如果一次成功的 OAuth 授权还能识别出用户在对应 IM 平台上的身份，可在 `OAuthConnector` 上传入可选的 `resolve_profile` 回调（Slack 与 Discord 就是用这种方式在完成授权时自动绑定渠道 Profile）。

## 3. `ChannelTentacle` + `McpTentacle` 双栖实现

单个 `Tentacle` 可以同时继承 `ChannelTentacle` 与 `OAuthMcpTentacle`（参考 `octomate/tentacles/slack/`），同时承担聊天渠道和 MCP 工具连接器两种角色。在 `serving` 属性中用配置开关（如 `config.mcp`）控制是否开放 MCP，方便运维单独启用聊天机器人。

## 4. 注册接入

1. 在 `octomate/config/mcp.py` 的 `McpConfigVariant` 中加入配置模型。
2. 在 `octomate/tentacles/mcp.py` 的 `build_mcp` 中增加对应 `case` 分支（在分支内延迟导入模块）。
3. `Octomate.connect` 会自动将所有 `McpTentacle` 注册到 `McpManager`，随即在 `Trunkline` 和 `Octomate MCP` 管理工具中可见。

延伸阅读：[MCP & OAuth 架构](/zh/concepts/architecture/mcp/) 与 [API Reference: MCP & OAuth](/zh/api/mcp/oauth/)。
