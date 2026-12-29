---
title: Habitats & Volumes
description: Octomate 如何通过 Habitat（native / SRT / SBX）隔离 Agent 执行、组合持久化用户 Volume 与可选 Git Worktree、提供 REH RPC 与沙箱 IDE（Habitat SSH），以及 Sandbox 测试矩阵与凭据隔离边界。
---

Octomate 将**Agent 在哪里执行**（`Habitat`）、**文件与凭据存在哪里**（`Volume` 与 `Profile`）以及**人如何检视和编辑同一个远端工作区**（`REH`、`Trunkline` 与**沙箱 IDE / `Habitat SSH`**）清晰分层。

## 持久化 `Volume` 与组合 `Workspace`

`Project` 是在 SQLite 中登记的**用户私有持久化 `Volume`**（`volumes` 与 `projects` 表）：

1. **按用户划分的持久化存储根（`.octomate/volumes/<owner_id>/`）：**
   - `projects/<project_id>` —— 在 `Trunkline` 或通过 `Octomate MCP`（`projects_create`）创建的具名持久化 `Project` Volume；其中的 Git 初始化、Remote、分支与提交完全由用户和 Agent 在 Habitat 中自主管理。
   - `tree/<volume_id>` —— 未绑定项目的对话获得的临时工作卷（`ephemeral=True`）；随时可通过 `projects_promote` 原地转正为具名持久化 `Project`，无需搬迁文件。
   - `environments/` —— 跨轮次复用的依赖环境与包缓存。
   - `attachments/` —— 供 Agent 轮次读取的聊天附件目录。
   - `tmp/` —— 按 Thread 隔离的临时目录（`TMPDIR`，位于 `<thread_id>/` 下）。
   - `profiles/<provider>` —— 按 Habitat Provider 隔离的 Home 目录（`native`、`srt`、`sbx`），持久化保存 `protected_paths`（例如 `.claude/.credentials.json`），即使移除对应 Tentacle 配置后保护规则依然保留。
2. **组合 `Workspace`（`WorkspaceManager.acquire`）：** 每次调用按需解析主 `Project` Volume（或临时 `tree`）、可选的 `additional_projects`，以及该用户的 `environments`、`attachments`、`tmp` 和与当前 Habitat 匹配的 `Profile` Volume，并与就绪的 `Habitat` 组合为 `Workspace`。
3. **可选的独立 Git `Worktree` 模式（`worktree=True`）：** 默认直接在持久化 `Project` Volume 内工作；当多条 Thread 需要在同一 Git 项目中并行修改时，开启 `Worktree` 模式会在 Project Volume 内部创建或复用 `.worktrees/<thread_id>`（要求 **Git 2.48+** 以保证跨 Habitat 挂载根路径的相对链接稳定）。
4. **未注册用户会话：** 回退至系统临时目录（`octomate-unregistered/<thread_id>`），不允许绑定持久化 Project。

## Habitat Provider、`REH` RPC 与沙箱 IDE

`Habitat`（`octomate/habitat/base.py`）统一封装运行时启动、并发卷挂载（`Mounts`：`home`、`environments`、`attachments`、`tmp`、`working`）、内置 **VSCodium `REH`（`1.143.17232+`）RPC 桥**（`octomate/habitat/reh/`）以及 **`Habitat SSH`**（`octomate/habitat/ssh.py`）。

- **`REH` RPC（`ManagedHabitat`）：** 支撑 `Trunkline` 远程文件浏览、全文搜索、Git Diff 审查与 `RemoteCommands` / `resident` 双工进程执行。
- **沙箱 IDE（`Habitat SSH`）：** 本机运行 `octomate login --ssh` 会自动安装基于 `ProxyCommand octomate habitat ssh-proxy` 的 OpenSSH 配置，经 OAuth 鉴权 WebSocket（`/api/threads/{thread}/workspace/ssh`）直连 Habitat 内置的 `AsyncSSH` 服务（`agent_forwarding=False`，服务端零暴露 SSH 端口），供终端或 VS Code `Remote-SSH` 一键直连沙箱内部。
- **单一 `HabitatManager` 与命名 `HabitatPool`：** 在 `config/octomate.yaml` 的 `habitats:` 下按名称声明 `HabitatPool`，由单个 `HabitatManager` 统一管理；多个 Agent 引用同一名称时共享该用户的运行时实例，空闲超过 `idle_timeout` 后释放进程但完整保留持久化 Volume。

### `native` Habitat 与适用边界

`native`（`NativeHabitat`）是零额外依赖的默认 Provider：Agent 进程直接运行在 Octomate 服务端宿主机上（归属运行服务的 OS 账号），Octomate **不再套设额外的容器、microVM 或 OS 沙箱层**，执行限制完全依赖各 Agent Harness 自身内置的 System Sandbox（例如 Claude Code 原生沙箱、Codex `workspace_write`、DeepSeek `workspace-write`）。

:::danger[`native` Habitat 暴露风险 — 仅限个人或受信任小团体使用]
`native` 模式**仅推荐用于个人自用或高度互信的小团体部署**：
- 所有用户的 Agent 都在同一台服务端宿主机与同一服务账号下运行，Octomate 仅在应用层划分目录，无法提供硬 OS / VM 租户隔离。
- 一旦对话切换至宽松权限（如 `full_access`、`danger-full-access`、`bypassPermissions`），或批准执行了任意 Shell 命令，Agent 进程即可触及宿主机服务账号可读写的全部文件、本地网络与同机其他数据。
- 如需多用户隔离、处理不可信外部内容或保护宿主机敏感凭据，请改用 **`SRT`** 或 **`SBX`**。
:::

:::note[Habitat 路径独立性]
始终将 `Volume` 视为仅在 `Habitat` 内部挂载的存储，不要假设 Core 宿主机可直接读写。跨边界传递 Transcript 或文件应使用内容或授权存储引用，并在目标 `Habitat` 内部解析路径。
:::

## Sandbox 隔离与测试矩阵

### 1. Habitat Provider 平台支持与边界对比

| 维度 | `native` | `SRT`（`workspace`） | `SBX`（`hosted`） |
|---|---|---|---|
| **推荐场景** | 个人自用 / 高度互信小团体 | macOS 本机与裸金属 Server | 多用户、容器化部署、严格凭据隔离 |
| **已验证宿主机平台** | macOS · Linux | **仅 macOS 已验证**（Linux / Windows 未验证） | **macOS 14+（Apple Silicon）** · **Ubuntu 24.04+（amd64/arm64 + KVM）** |
| **进程与文件隔离** | 仅靠各 Agent 自带 System Sandbox（宿主机进程） | `@anthropic-ai/sandbox-runtime`（macOS Seatbelt）+ `protected_paths` | 每用户独立持久 microVM（`@sha256` 不可变镜像） |
| **出站网络限制** | 无（沿用宿主机网络） | 支持域名黑名单（`denied_domains`） | 宿主机代理统一管控，与宿主机凭据隔离 |
| **跨调用 / 跨 Habitat 凭据隔离** | 仅目录划分，同宿主机账号无强边界 | `profiles/srt/` + `protected_paths` 物理隔离其他调用与 `SBX` | **最强**：宿主机代理托管凭据，永不挂载 `profiles/native/` 或 `profiles/srt/` |
| **Agent 自身 Shell 接触凭据风险** | **高**（宿主机服务账号权限范围内） | `Claude Code` 在 SRT 内时存在（见下方警示） | **零暴露**（Guest 内仅存占位符，且强制关闭 `ssh.agentForwardingEnabled`） |
| **沙箱 IDE（`Habitat SSH`）** | 支持（直连宿主机 Workspace） | 支持（Unix Socket + `AsyncSSH`，关闭 `agent_forwarding`） | 支持（直连 microVM 内部 `AsyncSSH`，关闭 `agent_forwarding`） |

### 2. Agent × Habitat 运行边界与测试覆盖矩阵

| Agent | `native` | `SRT`（macOS） | `SBX`（microVM） | 已验证边界与说明 |
|---|---|---|---|---|
| **`Claude Code`** | 宿主机（Claude 原生 Sandbox） | Harness 与工具均在 SRT 内运行 | 整体在 microVM 内运行（代理凭据） | 已验证跨调用隔离、原生 `Read`/`Edit` 拒绝规则、`SBX` 物理不可见及会话双向 Fork；`SRT` 自身任意 Bash 与 macOS Keychain 实订阅刷新待关注（见下） |
| **`Codex`** | 宿主机（Codex `workspace_write`） | 受管客户端 + SRT 工作区 | microVM 内运行（代理凭据） | 已验证按 Habitat 池化复用、权限校验、无 `os_sandbox` 降级保护与流式取消 |
| **`DeepSeek Harness`** | 宿主机（`workspace-write`） | 私有 Home 监听器 + SRT 工作区 | microVM 内运行 | 已验证独立私有 Home、进程回收与按 Habitat 池化复用 |
| **`Inkling`** | 宿主机进程 + Workspace 工具 | Core 驱动，工具在 SRT 内执行 | Core 驱动，工具在 microVM 内执行 | 认证与推理始终留在 Core；已验证工具执行、超时回收、并发读写与路径越界拦截 |
| **`ACP`（`acp_agent`）** | 宿主机（依赖外部 Provider 自身沙箱） | **部分隔离**：Provider 进程仍在宿主机，仅委托给 Client 的文件/终端落入 SRT | 整体在 microVM 内运行 | 已验证工作区越界/符号链接拦截与终端回收；`SRT` 无法验证外部 Provider 是否绕过委托 |

## 凭据隔离：`profiles/<provider>/`

用户存储将各 Habitat Provider 的 Home 目录物理隔离在 `profiles/` 下：

```text
.octomate/volumes/<owner_id>/
├── profiles/
│   ├── native/               # native Habitat 专属 Home 卷
│   ├── srt/                  # SRT Habitat 专属 Home 卷（带 protected_paths）
│   └── sbx/                  # SBX Guest 专属 Home 卷（仅含代理占位符）
├── projects/<project_id>/    # 具名持久化 Project 卷（可选 .worktrees/<thread_id>）
├── tree/<volume_id>/         # 临时对话卷（可原地转正为 Project）
├── environments/             # 可复用依赖环境与缓存
├── attachments/              # 聊天附件存放目录
└── tmp/                      # 按 Thread 隔离的临时目录（TMPDIR）
```

:::caution[SRT 与跨卷共享的已知暴露风险与边界]
1. **`Claude Code` 在 `SRT` 内的自身 Shell 边界：** `Habitat.mount_key` 与 `profiles/srt/`、持久化 `protected_paths` 以及原生 `Read`/`Edit` 拒绝规则已验证可阻断*其他* SRT 调用和 `SBX` 读取凭据；但由于 Claude Harness 与其 Shell 子命令当前共享同一个不可嵌套的 SRT 边界，在 Claude 自身 SRT 轮次中被批准执行的任意 Bash 命令仍可能读取其自身 Profile（且 macOS 真实订阅登录与 Keychain 跨 SRT 隔离、Windows 运行时目前尚未验证）。需要真正零暴露凭据隔离时，请使用 **`SBX`**。
2. **`ACP` 在 `SRT` 下的委托局限：** 外部 ACP Provider 进程运行在宿主机，仅其主动委托给 Octomate Client 的文件/终端操作进入 SRT；无法从协议层保证 Provider 不直接使用内置宿主机工具。
3. **共享卷风险：** 放入 `projects/`、`environments/` 或共享目录中的任何密钥都对同一用户的所有 Habitat 可见 —— 真实 Provider 凭据应留在宿主机认证、专属 `profiles/<provider>/` 或 `SBX` 代理凭据库中。
:::

接口详情见 [API 参考 → Habitats & Volumes](/zh/api/habitats/) 与 [开发 Habitat Provider](/zh/extend/guides/habitat/)。
