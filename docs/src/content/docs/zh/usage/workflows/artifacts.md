---
title: Artifacts
description: 管理归属单个用户的持久化 File、HTML 与交互式 MCP App Artifact，了解安全沙箱隔离预览、本地原生 App 捕获以及 Octomate MCP 增删改查工具。
---

**Artifact** 是归属单个 Octomate 用户的持久化交付物，独立于单条对话存在 —— 无论是 Agent 生成的静态 HTML 报告、上传的附件产物，还是交互式 **`MCP Apps`**，都可以跨 Thread 引用、检索并在鉴权沙箱中安全打开。

## 三种 Artifact 类型

| 类型 | 来源 | 展示与交互方式 |
|---|---|---|
| **`FileArtifact`** | 经 `artifact_create` 上传的文本或二进制文件（UTF-8 / Base64） | 在 `Trunkline` 展示带归属者鉴权的预览与下载卡片 |
| **`HtmlArtifact`** | `artifact_create` 上传的独立 HTML，或 `Codex` 生成的静态 HTML 可视化（Native 采集需在本机 CLI 用户配置开启 `attachments.upload_html_snapshots = true`） | 在隔离沙箱 iframe 内嵌渲染，支持折叠、全屏独立打开与重载 |
| **`McpAppArtifact`** | 上游 `MCP Proxy` 工具返回的交互界面，或**从本地 `Codex` / `Claude Code` 自动捕获的原生 App** | 在 `Trunkline` 以主题化交互卡片内联回放（支持经代理的安全回调），在 IM 渠道展示带鉴权链接的摘要卡片 |

## 在 `Trunkline` 与聊天 Channel 中查看

- **`Trunkline`：** 所有 `Artifact` 与 `MCP Apps` 会直接嵌入对应工具输出旁，提供 **Fold（折叠）**、**Open（在独立视图打开）** 与 **Reload（重载）** 控制；已保存的产物在 Run 结束后依然对所属用户长期可用。
- **IM 渠道（`Slack`、`Lark / Feishu`、`Discord`、`NapCat`）：** 通过 `artifacts` Feeler 输出包含标题、来源与绝对预览链接的摘要卡片；点击后仍需登录验证所有者身份。

## 通过 `Octomate MCP` 管理 Artifacts

已接入 `Octomate MCP` 的本地与远端 Agent 可按当前用户身份执行完整生命周期操作：

| 工具 | 作用 |
|---|---|
| `artifact_create` | 提交显式 UTF-8 或 Base64 内容（绝不读取宿主机磁盘路径）创建 `FileArtifact` / `HtmlArtifact`，返回鉴权链接 |
| `artifact_list` | 分页列出当前用户拥有的已保存 Artifact |
| `artifact_search` | 按标题与元数据检索已有 Artifact |
| `artifact_get` | 读取单个 Artifact 的元数据与访问信息 |
| `artifact_update` | 更新已有 Artifact 的标题、元数据或内容 |
| `artifact_delete` | 删除不再需要且未被引用的 Artifact |

> 把这份基准测试结果做成一个独立的交互式 HTML 报告，保存为 Artifact 并在回复里给我预览链接。

## 沙箱隔离与安全配置

在 `config/octomate.yaml` 的 `artifacts:` 下配置预览与沙箱 Origin：

```yaml
artifacts:
  path: /artifacts
  viewer_origin: https://octomate.example.com
  sandbox_origin: https://sandbox.octomate.example.com
```

- **`viewer_origin`：** 浏览器可达的控制台 Origin（不含路径与凭据），用于生成 IM 渠道卡片中的绝对预览链接；未设置时不生成跨端绝对预览卡片。
- **`sandbox_origin`：** 运行 HTML 与 `MCP Apps` 的独立沙箱 Origin，**必须与 `viewer_origin` 不同**（独立主机名或端口均可），以防止产物脚本访问控制台的 Session Cookie 或同源 API。
- **严格所有者鉴权：** 所有 Artifact 元数据、文件内容与沙箱回调均校验当前登录用户的归属权，不对外公开匿名访问。

完整配置字段见 [API 参考 → Artifacts Config](/zh/api/config/artifacts/)。
