---
title: MCP & OAuth
description: Octomate 内置 MCP Server、动态上游 MCP Proxy、按用户加密 OAuth Grant 与沙箱化 MCP Apps 的架构设计。
---

Octomate 在 MCP 体系中同时承担两种角色：一方面通过 `/mcp` 向所有 Agent **提供**统一的内置工具集，另一方面作为 **MCP Proxy** 动态代理每个用户接入的外部 MCP 服务，既避免污染系统 Prompt 前缀，又不向 Agent 暴露原始凭据。

## 跨运行时统一工具接口

- Driven `Claude Code` 进程内挂载工具；Driven `Codex` 携带临时 `mcp` Scope Token 访问 `/mcp`；`Inkling` 进程内加载等价能力；本地 Native Agent 默认通过各自 Harness 托管的 OAuth 授权连接 `/mcp`（无头场景亦可使用个人 `mcp` Scope API Key）。
- HTTP 请求由集成层通过可信 Header 标识上下文（绝不交由模型自行填参）：
  - `X-Octomate-Client`：本地运行时名称（`claude`、`codex`、`deepseek`）
  - `X-Octomate-Conversation`：Driven 对话 ID（与当前活跃 Run 及所有者校验匹配）

## 按需发现与上游代理

Octomate 不把全部外部工具 Schema 静态摊平到系统 Prompt，而是借助 `InstalledMcpProvider` 与 `ToolSearch` 提供按需发现和直接代理调用：

1. `mcp_list_servers` — 列出用户已启用的个人安装 Namespace（无自动前缀，如 `github` 或 `work/github`）。
2. `mcp_search_tools` / `mcp_list_tools` — 按 BM25 关键词排序、正则匹配或目标 Namespace 检索持久化工具目录。
3. **`InstalledMcpProvider`** — 将每个已启用安装的工具以 `<namespace>_<tool>`（斜杠转为下划线）按当前用户隔离暴露，并以该安装的加密凭据向缓存的上游 MCP Client 转发调用。

上游连接按 `(user, installation)` 池化缓存，超过空闲超时（`mcp_pool.idle_timeout`，默认 1 小时）或在停用/卸载时立即关闭。

## 按用户 OAuth 授权与安全边界

- **Offering 与 Installation 分离：** `tentacles.yaml` 定义全局可安装选项；每位用户的安装记录与 OAuth Grant 独立落库并用 `oauth.encryption_key` 加密存储。
- **私密投递授权：** 授权链接与设备码仅通过 `Trunkline` 或 `OAuthFeeler` 发往用户私聊，绝不回传给模型或发至群聊。
- **端点校验：** OAuth 类 MCP 要求 HTTPS 公网地址；`bare` 类型允许接入内网/本机服务。

## MCP Apps 托管架构

当代理的 MCP 工具返回交互式 `MCP App` 资源（`octomate/mcp/apps.py`）时，Octomate 将其持久化为归属当前用户的 `McpAppArtifact`，在 `Trunkline` 中以隔离沙箱 Frame 渲染，并在 IM Channel 中附带需登录校验的预览卡片。

详见 [API 参考 → MCP & OAuth](/zh/api/mcp/)。
