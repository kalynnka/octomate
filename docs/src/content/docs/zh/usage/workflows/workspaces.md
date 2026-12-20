---
title: Projects 与 Workspaces
description: 管理用户私有的持久化 Project Volume、可选 Git Worktree、Habitat（native / SRT / SBX）、Trunkline 文件与 Diff 审查、REH 与 Habitat SSH。
---

每次服务端驱动的任务都运行在用户专属的 **Habitat** 与组合 **Workspace** 中 —— **对 Agent 提供持久化 `Project Volume` 与受限 `Sandbox`，对人提供 `Trunkline` 远程文件浏览、`REH` 与 `Habitat SSH`**。

## 1. 创建、绑定或转正 `Project`

`Project` 是归属单个用户的持久化 **`Volume`**（`.octomate/volumes/<owner_id>/projects/<project_id>`）。你直接拥有该持久化目录，既可以放 Git 仓库（自由克隆、切分支、提交），也可以存放普通研究资料与文档。

- **在 `Trunkline` 中管理：** 打开 **Settings → Projects** 创建、重命名或查看你的项目；新建 Thread 时在底部输入框选择一个主 Project（以及可选的 **Additional Projects**）。
- **让 Agent 通过 `Octomate MCP` 操作：** 直接用自然语言让 Agent 列出、创建或更新 Project（`projects_list`、`projects_get`、`projects_create`、`projects_update`）。
- **将临时工作区原地转正：** 未绑定 Project 的 Thread 会获得一个临时 `tree` Volume（`volumes/<owner_id>/tree/<volume_id>`）。如果探索性工作决定长期保留，调用 `projects_promote`（或在 `Trunkline` 中转正）即可不搬动任何文件，原地升级为具名持久 `Project`：

> 把当前临时工作区原地转正为名为 `q4-research` 的持久化 Project。

- **中途绑定 Project：** 尚未绑定 Project 的 Thread，可在动手改文件前通过 [Gateway Teleport](/zh/usage/workflows/gateway/#teleport) 绑定指定 Project。

:::note[Thread 绑定规则]
每条 `Thread` 最多绑定一个主 `Project`（外加可选的 `additional_projects`），且只有任务线程（`thread` / `native_thread`）可以绑定 Project —— 顶层 DM 与群聊主界面保持未绑定状态。切换不同主 Project 时请开启新 Thread。
:::

## 2. 直接 Volume 模式与可选 `Worktree` 模式

| 模式 | 适用场景 | 文件与分支行为 |
|---|---|---|
| **直接 Volume 模式** *（默认）* | 单项目串行推进、文档/研究目录、长期维护仓库 | Thread 直接读写持久化 `Project` 目录，文件、依赖缓存与 Git 状态跨轮次与重启即时保留。 |
| **Git `Worktree` 模式** *（可选）* | 多条 Thread 并行修改同一 Git 仓库的不同分支 | Octomate 在 Project Volume 内的 `.worktrees/<thread_id>` 创建或复用独立 Git `Worktree`（需 **Git 2.48+** 以保证相对 Worktree 链接跨 Habitat 挂载路径不失效）。 |

## 3. 选择 `Habitat`（`native`、`SRT`、`SBX`）

每个 `Agent Tentacle` 通过 `config/octomate.yaml` 中的 `habitat: <name>` 指定执行环境：

| Habitat | 隔离边界 | 适用场景 |
|---|---|---|
| `native` | 宿主机 Workspace + 各 Harness 原生沙箱 | 个人可信机器，零额外依赖快速启用 |
| `srt` | 基于 `@anthropic-ai/sandbox-runtime` 的 OS 沙箱 + 隔离 `profiles/srt/`（macOS 已验证） | 无需 VM 的本机与裸机 Server 开箱隔离 |
| `sbx` | 每用户独立持久 microVM（`@sha256` 镜像）+ 代理托管凭据（永不挂载其他 `profiles/`） | 最严格的凭据隔离与容器化部署 |

以下用户共享 Volume 会随 Project Volume 一同自动挂载：

- `environments/` —— 跨项目复用的依赖缓存与运行环境
- `attachments/` —— 聊天上传的文件与媒体附件
- `profiles/<provider>/` —— 按 Habitat Provider 物理隔离并受 `protected_paths` 保护的凭据目录

## 4. 浏览远端文件、审查 Diff 或一键切入沙箱 IDE

无需手动 SSH 翻目录或反复拉分支，就能实时核对 Agent 在 Server 上做的改动：

- **远程文件树与全文搜索（`Trunkline` / `REH`）：** 在任意 Thread 旁打开工作台面板，免 SSH 直接浏览活跃 `Habitat` 的目录树、语法高亮预览文件，并全局搜索工作区文本一键跳转到命中行。
- **Git Diff 审查与行内批注（`Trunkline`）：** 并排审阅未暂存变更与 Agent 编辑记录，在具体代码或文档行留下行内评审批注并直接附入输入框发送给 Agent（任务运行中也可经 **Steer** 即时送达）。
- **一键沙箱 IDE（`Habitat SSH` + VS Code `Remote-SSH`）：** 需要完整编辑器与调试器深度介入时，在 `Trunkline` 顶部点击 **VS Code** 即可把本机 VS Code 直接连入 Agent 所在的同一个隔离沙箱（`native`、`SRT` 或 `SBX` microVM），服务端无需暴露任何 SSH 端口。首次在工作机配置仅需两步：
  1. 在 VS Code 安装 **Remote - SSH** 并在用户设置开启 `"remote.SSH.remoteServerListenOnSocket": true`（`Habitat` 使用 Unix Socket，必须开启）。
  2. 执行一次 `octomate login --ssh`（或用 `octomate habitat ssh-config <thread_id>` 导出单条线程配置），即可通过 WebSocket 隧道（`/api/threads/{thread}/workspace/ssh`）直连任意 Thread 的沙箱 IDE 或终端（详见 [Trunkline → 沙箱 IDE](/zh/usage/channels/trunkline/#沙箱-ide一键直连隔离-habitat)）。

## 5. 结束并释放工作区

当使用 Worktree 或临时工作区的任务全部审查并交付完毕后，可以让 Agent 执行 **Dismiss**（`gateway_dismiss`）释放工作区。释放前会自动保存最终状态，且完整对话历史不受影响。日常暂停无需释放，留待任务真正收尾时再执行。

存储目录结构、凭据隔离与 `REH` 机制详见 [Habitats & Volumes](/zh/concepts/architecture/habitats-and-volumes/)。
