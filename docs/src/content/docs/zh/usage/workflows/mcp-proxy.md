---
title: MCP Proxy
description: 在任意支持 Agent 与多端 Channel 中安全调用个人已接入的外部 MCP 服务，支持按需检索、暂停、重连与卸载。
---

通过 [MCP Connectors](/zh/usage/mcp/) → [Trunkline 与对话管理](/zh/usage/mcp/manage/) 安装并授权外部 MCP 服务后，Octomate 会以你的个人 Namespace（如 `github` 或 `work/github`，不自动附加域前缀）动态代理上游工具调用 —— 既不向 Agent 暴露原始 Token，也不把海量外部工具 Schema 静态塞进系统 Prompt。

## 支持的 Agent 与跨端复用

- **支持的 Agent：** `Inkling`、服务端驱动的 `Claude Code`、`Codex`、`ACP`，以及接入了 [Octomate MCP](/zh/usage/workflows/octomate-mcp/) 的本地 Native Agent。（服务端驱动的 `DeepSeek Harness` 暂不支持调用代理 MCP 服务。）
- **跨 Channel 共用：** 将各个聊天平台的 Profile [绑定到同一个 Octomate 账号](/zh/get-started/operations/accounts/#绑定聊天平台-profile)后，在 `Trunkline`、`Slack`、`Lark / Feishu`、`Discord`、`NapCat` 与本机终端均可直接调用同一批个人 Namespace，无需重复安装。

## 日常使用方式

首次接通建议先发一条轻量的只读请求验证连通性与权限：

> 用我的 `github_work` 连接，列出 `<owner>/<repo>` 里未关闭的 Pull Request。

如果同一服务绑定了多个账号（例如 `github_work` 和 `github_personal`），在提问中明确写出 Namespace 名称即可。Agent 会通过 `mcp_list_servers`、`mcp_search_tools`（支持关键词排序与正则匹配）和 `mcp_list_tools` 按需发现工具再发起调用。

## 暂停、重连与卸载连接

- **暂停 / 恢复：** 直接告诉 Agent（*「先停用我的 `tracker_work` 连接」*），或在 `Trunkline` → **MCP → Installed** 切换开关。停用会立即关闭缓存的上游连接，同时保留安装记录与加密凭据，之后可随时恢复而无需重新授权。
- **OAuth 失效重连：** 当上游 Token 过期或被吊销时，在 **MCP → Installed** 点击 **Connect**（或 **Continue**）重新走完授权，再用一条只读请求验证。
- **彻底移除：** 在 **MCP → Installed** 点击 **Remove** → **Confirm remove**，从 Octomate 删除该安装记录及本地加密凭据。注意：在 Octomate 移除连接并**不会**自动撤销上游服务商侧的应用授权，如需彻底收回权限，请同时在服务商账号的已授权应用设置中手动撤销。

## 常见排查

1. 打开 `Trunkline` → **MCP → Installed**，确认连接处于 **Enabled** 且状态为 **Ready**（非停用或等待授权）。
2. 状态正常但 Agent 找不到该连接时，检查当前对话是否归属同一已绑定 Octomate 账号，以及所用 Agent 是否在支持列表中。
3. 上游 MCP 服务新增或修改了工具定义后，可让 Agent 调用 `mcp_refresh_catalog` 刷新目录缓存。
