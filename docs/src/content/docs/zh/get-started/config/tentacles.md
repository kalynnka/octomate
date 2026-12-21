---
title: Tentacles 配置
description: 在 config/tentacles.yaml 中注册 Agent、Channel、ACP 与 MCP Connector，并了解加载校验规则。
---

Agent、Channel、ACP 与 MCP Connector 都是 **Tentacle**，统一在 `config/tentacles.yaml` 的 `tentacles:` 下声明。每个 YAML 键即该 Tentacle 的永久 ID，`type` 指定具体实现。

## 最小可用配置

以一个 Agent 加 FastAPI 控制台 Channel 起步：

```yaml
tentacles:
  claude:
    type: claude
    permission_mode: default
  fastapi:
    type: fastapi
    agents: [claude]
```

构建前端后另加一个带 `static_dir` 的 `type: trunkline` 块，由 Octomate 直接托管静态前端（Docker 部署由独立 `trunkline` 容器托管前端，无需添加该块）。使用 `Codex` 时将 `type` 设为 `codex`、`permission_mode` 设为 `user_review`。

## 支持的 Tentacle 类型

| 类别 | `type` 取值 | 使用指南 |
|---|---|---|
| **Agents** | `claude`、`codex`、`deepseek`、`inkling`、`acp_agent` | [使用指南 → Agents](/zh/usage/agents/) |
| **ACP Server** | `acp` | [使用指南 → ACP](/zh/usage/agents/acp/) |
| **Channels** | `fastapi`、`slack`、`lark`、`discord`、`napcat` | [使用指南 → Channels](/zh/usage/channels/) |
| **Web UI** | `trunkline` | [使用指南 → Trunkline](/zh/usage/channels/trunkline/) |
| **MCP Connectors** | `bare`、`oauth`、`oauth_discovery` | [使用指南 → MCP Connectors](/zh/usage/mcp/) |

## 添加 Channel 或 MCP Connector

在已有的 `tentacles:` 下追加新条目，并为每个 Channel 指定至少一个已启用的 Agent ID：

```yaml
  discord:
    type: discord
    agents: [claude]
```

凭据可直接写在 YAML 中，或通过 `OCTOMATE__TENTACLES__<ID>__<FIELD>` 环境变量提供（使用 `.env` 时删除 YAML 同名占位符）。`agents` 列表中的第一个 ID 负责响应新对话，其余 ID 作为可选 Route。

MCP Preset 配置请见 [Presets 与 YAML 配置](/zh/usage/mcp/presets/)。

## 加载器校验规则

启动时配置加载器会严格检查以下规则：

- **每种原生 Agent 类型（`claude`、`codex`、`deepseek`）只能声明一次**（无论是否启用），因为它们分别绑定固定 Hook 路由（`/hooks/<runtime>`）。
- **入站 `acp` 只能声明一次**；出站 `acp_agent` 需要指定 `provider`，可声明多个。
- **IM Channel 与 MCP Connector 可自由声明多个**，例如两个 `lark` 键对应两个独立机器人与各自 Thread 集合。
- **每个 IM Channel 必须引用至少一个已启用的 Agent**，无效引用会在启动时一次性报出。
- **`Inkling` 必须至少配置一个 Model**；外部 Harness 驱动的 Agent 会自动发现自身模型目录。
- **保持 Tentacle ID 稳定。** Profile、Thread 与 MCP 安装记录都绑定该 YAML 键名；改名不会自动迁移已有数据库记录。
- **`enabled` 默认为 `true`。** 禁用的配置块在启动时仍会做结构校验，因此必须包含必填字段。

修改 `tentacles.yaml` 后请执行[只读配置校验](/zh/get-started/config/server/#只读校验配置)再重启 Octomate。完整字段定义见 [API 参考 → Configuration](/zh/api/config/)。
