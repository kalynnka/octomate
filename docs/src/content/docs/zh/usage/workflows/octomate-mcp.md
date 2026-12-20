---
title: Octomate MCP
description: 通过单一 MCP 端点将 Gateway、Projects、History、Artifacts、Skills 与 MCP Proxy 工具直接接入本地与远端 Agent。
---

`Octomate MCP`（`/mcp`）通过单一 Streamable-HTTP MCP 服务端，将 Octomate 内置工具与你已授权的 `MCP Proxy` 服务暴露给本地和远端 Agent。

## 提供的工具分组

| 命名空间 / 分组 | 工具列表 | 用途 |
|---|---|---|
| **Gateway** | `gateway_inspect`、`gateway_summon`、`gateway_teleport`、`gateway_scheme`、`gateway_send`（`Inkling` 另含 `gateway_commission`、`gateway_whisper`） | 跨 Agent / 跨 Channel 调度与本地任务 `Teleport` |
| **Projects** | `projects_list`、`projects_get`、`projects_create`、`projects_update`、`projects_promote` | 查询、创建、更新持久 `Project Volume`，或原地转正临时工作区 |
| **History** | `history_search`、`history_read_before`、`history_read_after` | 跨渠道历史全文检索（支持中英文索引）与上下文回读 |
| **Artifacts** | `artifact_create`、`artifact_get`、`artifact_list`、`artifact_search`、`artifact_update`、`artifact_delete` | 上传、检索、更新与删除归属用户的 `File` / `HTML` / `MCP App` 产物 |
| **Skills** | `skill_install`、`skill_remove` + FastMCP Skill 资源 | 安装、发现、读取与卸载用户私有 `Skill Pack` |
| **MCP Proxy & OAuth** | `mcp_list_tentacles`、`mcp_list_servers`、`mcp_list_tools`、`mcp_search_tools`、`mcp_install`、`mcp_uninstall`、`mcp_enable`、`mcp_disable`、`mcp_refresh_catalog`、`oauth_connect`、`oauth_confirm`、`oauth_link_profile` | 管理与检索已安装的上游 MCP 服务（支持正则与语义排序）及私密 OAuth 授权 |

:::note[任务清单 / Todo 工具归属]
会话 Todo 工具已迁移至 `Inkling` 的内置能力，不再通过 `Octomate MCP` 暴露；`Claude Code`、`Codex`、`DeepSeek` 与 `ACP` 直接使用各自原生的任务清单机制并在支持渠道上渲染。
:::

## 接入方式

- **服务端驱动会话（`Claude Code`、`Codex`、`Inkling`、`ACP`）：** Octomate 会按当前用户身份自动挂载，无需手动配置。（服务端驱动的 `DeepSeek Harness` 暂未挂载 Octomate MCP。）
- **本机原生会话：** 参阅 [接入本地 Agent](/zh/get-started/clients/) 运行 `octomate <runtime> mcp install` 并重启对应 Agent。

## 只读工具与写操作

只读工具（`gateway_inspect`、`projects_list`、`projects_get`、`history_*`、`artifact_list`/`get`/`search`、`mcp_list_*`、`mcp_search_tools`）均标记为只读注解，像 `Codex` 等运行时可免审批直接调用；会产生状态变更的操作（如 `gateway_teleport`、`gateway_summon`、`projects_create`、`skill_install`、`mcp_install`）遵循各运行时常规审批策略。

## 常见使用示例

- **查看可用路由：** *「调用 `gateway_inspect` 看看有哪些可用的 Agent 和目标渠道。」*
- **把本地任务迁到 Server：** *「把这个会话 Teleport 到我的 Trunkline，让它在 Server 上继续跑。」*
- **把临时目录转正为 Project：** *「调用 `projects_promote` 把当前临时工作区保存为名为 `q4-research` 的 Project。」*
- **检索已接上游工具：** *「用 `mcp_search_tools` 找一下我的 GitHub Issue 工具并列出 `<owner>/<repo>` 的未关闭 Issue。」*

默认 OAuth 模式下凭据由各 Harness 自动刷新；若授权被吊销，重新执行对应登录命令（`claude mcp login octomate` / `codex mcp login octomate` / `octomate deepseek mcp login`）。若采用 `--api-key` 模式，轮换 API Key 后需更新 `octomate configure --token ...`、按原 Scope 重新执行 `octomate <runtime> mcp install --api-key` 并重启 Agent。
