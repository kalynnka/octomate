---
title: Trunkline
description: Octomate 原生 Web 工作台 —— 分页 Thread 侧栏、时间线搜索、远端文件浏览与全文搜索、Git Diff 与行内批注、Projects、Skills、Artifacts、Habitat SSH 与设置。
---

`Trunkline` 是 Octomate 内置的 **Agent 优先 Web 工作台**。在这里你可以开启与续跑私有 Thread、跨渠道查看所有已绑定平台与本地原生会话的实时进展、免 SSH 浏览远端 `Habitat` 文件与全文检索、审查 Git Diff 并发送行内批注、管理 `Projects` / `Skill Packs` / `MCP` 连接，以及在需要深度编辑时一键拉起直连隔离环境的**沙箱 IDE**。

## 配置与构建

控制台 API（`type: fastapi`）与静态 SPA 托管（`type: web`）拆分为两个独立 Tentacle：

```yaml
tentacles:
  fastapi:
    type: fastapi
    agents: [claude, inkling]
  my_ui:                 # Docker 或纯 API 模式可省略
    type: web
    static_dir: /srv/my-ui/dist
```

你可以将 `my_ui` 换成自选名称。将 `static_dir` 指向包含 `index.html` 的构建目录，既可以使用 Octomate 应用，也可以使用自己的前端。每台服务器只启用一个 Web 前端，挂载在 `/`。

- 需要在 `config/auth.yaml` 中配置 `auth:`。浏览器同源请求采用 `HttpOnly` Session Cookie 认证，所有写请求须携带 `X-Octomate-Request: 1`。
- 请保持 `type: fastapi` 块的 YAML 键名稳定（存量部署保留原 `trunkline` 键名，全新部署可使用 `fastapi`）：Thread 与 Profile 会将该键名记录为 `channel_tentacle_id`。
- 本地构建执行 `pnpm --dir app install --frozen-lockfile && pnpm --dir app build`（开发模式运行 `pnpm --dir app dev` 于 `http://localhost:5173`，自动代理 `/api` 与 `/oauth` 至 `127.0.0.1:8000`）。

### 原生配套应用与 `Habitat SSH` OAuth 登录

在 `config/auth.yaml` 中配置 `auth.oauth_issuer_url`（若前端部署在独立域名则补充 `auth.oauth_ui_url`）后，原生配套客户端与 `octomate login --ssh` 可直接通过 Trunkline 授权页完成登录，无需复制密码或 API Key：

```yaml
auth:
  oauth_issuer_url: https://octomate.example.com
```

`api:read` 仅开放只读查看；`api:write` 开放发言、中断、调度与审批响应。详见 [API 参考 → Accounts & OAuth](/zh/api/config/auth/)。

## 核心工作台能力

### 统一 Thread 视图、实时时间线与输入器

- **分页 Thread 侧栏与快速启动：** 在全新设计的侧栏集中浏览 `Trunkline`、`Slack`、`Lark`、`Discord`、`NapCat` 与本机原生会话，经 WebSocket（`/api/trunkline/live/user` 与 `/api/trunkline/live/activity`）实时更新，支持快速新建 Agent 运行。
- **增量历史加载与时间线搜索：** 长对话按滚动增量加载历史消息，内置时间线搜索（`POST /api/trunkline/threads/{thread_id}/messages/search`）支持在线程内搜索关键词直达任意历史节点。
- **异步执行与实时同步：** 任务在服务端异步持续执行，中途切走或关掉标签页都不中断；再次打开 Thread 时先建立 `/api/trunkline/live?thread_id=...&replay=batch` 订阅再拉取持久化账本，随时无缝接上当前进度。
- **运行中跟进与 Steer：** Steering 是 Octomate 所有 Channel 通用的能力；在 `Trunkline` 中，当 Agent 正在执行且 Harness 就绪后，底部输入器会直接提供 **Stop（`■`）** 与 **Steer（`↵`）** 按钮（见 **Settings → Preferences → Composer**），按 `Enter`（展开模式下按 `⌘↵` / `Ctrl+↵`）即可随时追发补充指令、附件或 Diff 行内评审批注（各运行时行为见 [Threads 与聊天室](/zh/usage/workflows/threads/#运行中跟进与-steer)）。
- **Model、Effort、权限与媒体附件：** 首条消息可选 Agent、Model、主/附加 `Projects`、可选 `Worktree` 模式与推理档位；支持随时切换 `/effort [level]` 与权限模式；支持图片、视频与 PDF 附件上传与持久化缩略图预览。
- **斜杠命令面板（`/`）：** 分组展示 **Gateway** 命令（`/summon`、`/teleport`、`/effort`、`/new`）以及当前 Agent 的原生命令与 Skill，并对不可用项就地标明原因。

### Teleport 与 Summon

- 通过顶部组合按钮或 `/` 命令触发 **Teleport** 或 **Summon**。
- **Teleport** 逐级浏览可用落点（`Trunkline`、`Slack`、`Lark`、`Discord` 服务器与频道），将私有会话（含本机 `Claude Code` 或 `Codex` 会话）连同历史、Model、Effort、权限配置与项目绑定完整分叉至独立服务端线程。
- **Summon** 携简报将当前 Thread 移交给另一可用 Agent。

### 远端文件浏览器、全文搜索与 Diff 审查（`REH`）

- **Workspace 文件树与预览：** 免配置 SSH，经 `REH` 跨 Thread 浏览远端 `Habitat` 目录并直接预览文件内容。
- **Workspace 全文搜索：** 在当前工作区内全文检索代码或文档，点击直接跳转对应文件与行号。
- **Git Diff、Agent 编辑记录与行内批注：** 并排审查 Git 变更与 Agent 历史编辑，直接在代码行间写 Review Comment 发回对话，并在工作台内直接管理 Git 变更。

### 沙箱 IDE（一键直连隔离 `Habitat`）

`Trunkline` 保持 Agent 协作导向而不试图在浏览器里重造重型编辑器；当你需要完整编辑器、快捷键、调试器与插件生态深度介入时，点击顶部 **VS Code** 按钮即可一键拉起**沙箱 IDE**，直接接入 Agent 所在的同一个隔离 `Habitat`（`native`、`SRT` 乃至 `SBX` microVM）：

- **零暴露 SSH 端口的沙箱直连：** 经 OAuth 鉴权的 WebSocket SSH 隧道（`/api/threads/{thread}/workspace/ssh`，关闭 `agent_forwarding`）直达隔离沙箱内部，服务端无需开放公网 SSH 端口，你与 Agent 实时共享同一份 `Project Volume`、运行环境与文件变更。
- **本地 Native 会话同样直达：** 若当前查看的是本机同步的 Native 会话，点击 **VS Code** 会直接打开本地目录并唤起对应的 Claude Code / Codex 插件会话。
- **每台电脑仅需配置一次 Remote-SSH：**
  1. 在本机 VS Code 安装 **Remote - SSH** 扩展，并在用户设置中开启 Unix Socket 支持（`Habitat` 必须开启，否则会报错 `Failed to parse remote port`）：
     ```json
     "remote.SSH.remoteServerListenOnSocket": true,
     "remote.SSH.remotePlatform": {
       "macos.*.octomate.invalid": "macOS",
       "linux.*.octomate.invalid": "linux"
     }
     ```
  2. 在本地终端执行一次 `octomate login --ssh --url 'https://octomate.example.com'` 授权 `habitat:ssh` 并写入 `~/.ssh/config` 的 `Include` 规则。
  3. 回到 `Trunkline` 点击 **VS Code → Open in VS Code** 即可进入该 Thread 的专属沙箱 IDE。

### Artifacts 与 MCP Apps

- 代理返回的 `MCP Apps`、上传的 `File`/`HTML` 产物、`Codex` 静态 HTML 可视化以及**从本地 `Codex` / `Claude Code` 自动捕获的原生 App** 均以主题卡片嵌入时间线，支持**折叠**、**独立全屏打开**与**重载**。
- 所有产物严格按所有者身份鉴权隔离。详见 [Artifacts](/zh/usage/workflows/artifacts/)。

### Projects、Skills、Habitats、MCP 与设置面板

Trunkline 设置抽屉将个人与部署级管理按模块分组，改动均即时生效、无需重启服务：

| 设置分组 | 可管理内容 |
|---|---|
| **Dashboard 与 Agents** | 查看已注册 Agent、活跃驱动/同步会话数、动态探测到的 `(model, effort)` 路由及 Gateway 状态 |
| **Projects 与 Habitats** | 创建、重命名、归档或转正持久化 `Project Volume`，实时查看个人 `Habitat` 运行状态 |
| **MCP 与 Skills** | 安装、OAuth 授权、启停、重连或卸载 `MCP` 连接器；安装与管理 `Skill Pack`（GitHub / Vercel `npx skills add` / ZIP） |
| **Profile 与 API Keys** | 管理绑定的聊天平台身份、修改密码以及签发/吊销分权 API Key（`hooks`、`mcp`、`acp`） |
| **Preferences（`Appearance` 与 `Composer`）** | 浏览器本地主题外观偏好，以及运行中跟进发送行为（`Steer`） |
