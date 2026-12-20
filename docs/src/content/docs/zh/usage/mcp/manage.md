---
title: Trunkline 与对话管理
description: 在 Trunkline 面板或聊天对话中安装预置 MCP Offering、接入自定义 Streamable HTTP 端点，并完成 OAuth 授权。
---

通过 `Trunkline` 的 **MCP** 面板（或直接在聊天对话中）即可安装运维预置的 MCP Offering，或按 URL 接入自定义远端 MCP 服务。每条安装记录严格归属个人账号 —— 你完全可以为同一服务商分别建立 `work` 与 `personal` 两个独立 Namespace。

## 前置条件

- **Bearer Token 端点：** 服务端需配置 `oauth.encryption_key`。
- **OAuth 端点：** 服务端需同时配置 `oauth.encryption_key` 与 `oauth.callback_base_uri`（且发起授权的浏览器可访问该 Origin，见 [Server 与路径](/zh/get-started/config/server/)）。

服务端配齐上述两项后，用户随时可以自助安装、授权、启停和删除 MCP 连接，无需修改 `tentacles.yaml` 或重启 Octomate。所有凭据均使用 `oauth.encryption_key` 加密落库。

## 安装已配置的 Offering

1. 在 `Trunkline` 打开 **MCP → Tentacles**，找到目标服务点击 **Install**（或点 **+ Install MCP** 并在 **Source** 中选择该 Offering）。
2. 确认展示用 **Name** 与个人唯一 **Namespace**（从 Offering 安装时会自动预填该 Offering 的 ID，例如 `github`；也可用可选域前缀区分多账号，如 `work/github`，系统**不会**自动添加前缀）。端点地址与 OAuth 客户端参数由 Offering 自动填充。
3. 点击 **Install MCP**。界面自动切至 **Installed**；若是 OAuth 类 Offering，会直接弹出授权对话框。

如果列表中找不到某个 Offering，请让运维在 `config/tentacles.yaml` 中启用对应 Tentacle（见 [Presets 与 YAML](/zh/usage/mcp/presets/)）并重启 Octomate。

## 添加自定义远端端点

1. 打开 **MCP** 并点击 **+ Install MCP**，保持 **Source** 为 **Custom Endpoint**。
2. 填写 **Name**（如 `Tracker · Work`）与 **Namespace**（如 `tracker` 或带可选域前缀的 `work/tracker`）。
   - Namespace 由 1 段或 `domain/name` 两段组成；每段须以小写字母开头，仅允许小写字母、数字、`_` 或 `-`（1–64 字符），在个人账号内唯一，且系统不会自动补加任何域前缀。安装后可在 **MCP → Installed** 直接点击 Namespace 单元格在线改名。
3. 填写远端 **Endpoint**（如 `https://tools.example.com/mcp`）：必须是 Octomate Server 可访问的 HTTPS Streamable HTTP 地址，不能携带内嵌凭据、Query String 或 Fragment。
4. 选择 **Authentication（认证方式）**：

| 选项 | 需要提供的内容 |
|---|---|
| **None** | 无需凭据，服务允许匿名请求 |
| **Bearer token** | 粘贴个人 Bearer Token（仅对该安装生效并加密存储） |
| **OAuth** | 安装完成后通过浏览器走服务商 OAuth 授权 |

5. 点击 **Install MCP**。自定义端点仅支持远端 Streamable HTTP 服务，不会拉起本地 stdio 进程。自定义 OAuth 要求上游服务端提供 OAuth 发现元数据并支持动态客户端注册或 Client Metadata Document；若服务商要求提前手动注册 OAuth App，则需由运维配置 `type: oauth` Tentacle。

## 完成 OAuth 授权

### 在 Trunkline 中完成

1. 在授权弹窗选择 **Method**（自定义端点使用 **Browser**；预置 Offering 通常还提供 **Device code**），点击 **Continue**。
2. 在服务商页面完成登录与授权确认。Browser 模式会打开新标签页（可用 **Open authorization** 重新打开）；Device code 模式请复制页面显示的一次性授权码并前往授权链接输入。
3. 回到 `Trunkline` 点击 **Check status**，等待状态变为 **Ready**。若中途关闭了弹窗，在安装列表中点击 **Connect** 或 **Continue** 即可继续。

### 在聊天对话中完成

在支持私密投递的已绑定对话（`Trunkline`、`Slack`、`Lark / Feishu`、`Discord`）中，直接让 `Inkling`、`Claude Code` 或 `Codex` 帮你安装并授权：

> 列出可用的 MCP Offering，帮我把 GitHub 安装为 `github_work`，然后用 Device Code 方式引导我授权。

Agent 会创建安装记录并通过 `OAuthFeeler` 私密发送授权链接与设备码 —— 切勿在聊天框粘贴密码或 Token。在浏览器完成确认后回复 Agent：

> 我已经完成 GitHub 授权了，帮我确认一下 `github_work` 是否已就绪。

*（注意：独立的本机 Native MCP 会话没有私密消息投递渠道，请直接在 `Trunkline` 完成首次授权。）*

## 验证连通性

保存安装记录本身不会探测上游是否可达。确认列表状态为 **Enabled** 且 **Ready** 后，用一条只读请求验证：

> 用我的 `tracker_work` 连接，列出分配给我的待办任务。

跨 Channel 复用、暂停、重连与卸载连接请参阅 [MCP Proxy](/zh/usage/workflows/mcp-proxy/)。
