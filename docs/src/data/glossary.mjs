/**
 * Single source of truth for Octomate domain concepts across:
 * 1. Inline hover tooltips (via Sätteri HAST plugin in `docs/astro.config.mjs` + `PageFrame.astro`)
 * 2. Core Concepts onboarding & Vocabulary pages
 *
 * Keep definitions concise (1–2 sentences) and verified against `main`.
 * Never translate Octomate domain terms or technical terms in `zh`.
 */

export const GLOSSARY = [
  {
    id: 'tentacle',
    term: 'Tentacle',
    aliases: ['Tentacles', 'Tentacle'],
    category: { en: 'Integration', zh: '集成单元' },
    summary: {
      en: 'A lifecycle-managed integration owned by Octomate core — either an Agent Tentacle (runtime), Channel Tentacle (chat/UI surface), or MCP Tentacle (tool connector).',
      zh: '由 Octomate Core 统一管理生命周期的集成单元，分为三类：Agent Tentacle（运行 AI Agent）、Channel Tentacle（聊天平台或 Web 界面）与 MCP Tentacle（外部工具连接器）。',
    },
    href: { en: '/en/get-started/core-concepts/#tentacle', zh: '/zh/get-started/core-concepts/#tentacle' },
  },
  {
    id: 'agent-tentacle',
    term: 'Agent Tentacle',
    aliases: ['AgentTentacle', 'Agent Tentacles', 'Agent Tentacle'],
    category: { en: 'Integration', zh: '集成单元' },
    summary: {
      en: 'Wraps an AI agent runtime (Claude Code, Codex, DeepSeek Harness, ACP, or built-in Inkling) so Octomate can run turns, stream events, handle approvals, and ingest native CLI sessions.',
      zh: '封装 AI Agent 运行时（Claude Code、Codex、DeepSeek Harness、ACP 或内置 Inkling），负责驱动轮次执行、流式事件输出、审批暂停以及采集本地原生 CLI 会话。',
    },
    href: { en: '/en/usage/agents/', zh: '/zh/usage/agents/' },
  },
  {
    id: 'inkling',
    term: 'Inkling',
    aliases: ['Inkling'],
    category: { en: 'Agent', zh: '内置 Agent' },
    summary: {
      en: 'Octomate’s built-in fallback Agent Tentacle powered by pydantic-ai-harness (not a standalone LLM or the open-source model of the same name). Runs in-process with any configured model provider without an external CLI harness.',
      zh: 'Octomate 内置的兜底 Agent Tentacle，基于 pydantic-ai-harness 在服务端进程内运行（与同名开源模型无关）；无需依赖外部 CLI Harness，接入任意已配置的模型 Provider 即可直接使用。',
    },
    href: { en: '/en/usage/agents/inkling/', zh: '/zh/usage/agents/inkling/' },
  },
  {
    id: 'channel-tentacle',
    term: 'Channel Tentacle',
    aliases: ['ChannelTentacle', 'Channel Tentacles', 'Channel Tentacle'],
    category: { en: 'Integration', zh: '集成单元' },
    summary: {
      en: 'Connects a chat or UI surface (Trunkline, Slack, Lark / Feishu, Discord, NapCat), translating inbound messages into signals and rendering outbound runs through Feelers.',
      zh: '对接聊天或交互界面（Trunkline、Slack、Lark / Feishu、Discord、NapCat），将入站消息转为 Signal 派发给 Agent，并通过 Feelers 将出站进度渲染回对应平台。',
    },
    href: { en: '/en/usage/channels/', zh: '/zh/usage/channels/' },
  },
  {
    id: 'mcp-tentacle',
    term: 'MCP Tentacle',
    aliases: ['McpTentacle', 'MCP Tentacles', 'MCP Tentacle', 'MCP Connector', 'MCP Connectors'],
    category: { en: 'Integration', zh: '集成单元' },
    summary: {
      en: 'An upstream MCP server offering configured by the operator (bare, OAuth, or preset) that users can install once and share across all their local and remote agents.',
      zh: '由管理员配置的上游 MCP 服务模板（bare、OAuth 或内置 Preset），用户安装并授权一次即可在所有本地与远端 Agent 中共享。',
    },
    href: { en: '/en/usage/mcp/', zh: '/zh/usage/mcp/' },
  },
  {
    id: 'habitat',
    term: 'Habitat',
    aliases: ['Habitats', 'Habitat'],
    category: { en: 'Execution', zh: '执行环境' },
    summary: {
      en: 'A user-scoped execution environment (native, SRT, or SBX) that mounts persistent Volumes inside a confined Sandbox for agents and exposes REH / SSH for human inspection and IDE editing.',
      zh: '面向单个用户的远端执行环境（native、SRT 或 SBX）：对 Agent 提供挂载持久化 Volume 的受限 Sandbox，对人提供 REH 与 SSH 用于文件浏览及本机 IDE 直连。',
    },
    href: { en: '/en/concepts/architecture/habitats-and-volumes/', zh: '/zh/concepts/architecture/habitats-and-volumes/' },
  },
  {
    id: 'volume',
    term: 'Volume',
    aliases: ['Project Volume', 'Project Volumes', 'Volumes', 'Volume'],
    category: { en: 'Storage', zh: '持久化存储' },
    summary: {
      en: 'A persistent, owner-scoped storage root mounted into a Habitat — holding Projects, temporary chat trees, reusable dependency environments, attachments, or isolated credential Profiles.',
      zh: '归属单个用户的持久化存储目录，按需挂载进 Habitat —— 分别承载 Project、临时对话目录、可复用依赖环境、附件以及按环境隔离的凭据 Profile。',
    },
    href: { en: '/en/concepts/architecture/habitats-and-volumes/', zh: '/zh/concepts/architecture/habitats-and-volumes/' },
  },
  {
    id: 'profile',
    term: 'Profile',
    aliases: ['Profiles', 'Profile'],
    category: { en: 'Isolation', zh: '隔离边界' },
    summary: {
      en: 'Either a habitat-specific credential home (`volumes/<owner>/profiles/<provider>`) isolating harness secrets across sandboxes, or a linked IM channel identity attached to your Octomate account.',
      zh: '在 Habitat 中指按 Provider 隔离的专属 Home 目录（`volumes/<owner>/profiles/<provider>`），用于保护各运行时的凭据；在账号体系中指绑定到 Octomate 用户的 IM 渠道身份。',
    },
    href: { en: '/en/concepts/architecture/habitats-and-volumes/', zh: '/zh/concepts/architecture/habitats-and-volumes/' },
  },
  {
    id: 'project',
    term: 'Project',
    aliases: ['Projects', 'Project'],
    category: { en: 'Workspace', zh: '工作区' },
    summary: {
      en: 'A user-owned, named persistent Volume that threads bind to for long-lived work. Created in Trunkline or via MCP (`projects_create` / `projects_promote`).',
      zh: '归属单个用户的具名持久化 Volume，可供多条 Thread 绑定并持续协作，可在 Trunkline 或通过 MCP（`projects_create` / `projects_promote`）创建。',
    },
    href: { en: '/en/usage/workflows/workspaces/', zh: '/zh/usage/workflows/workspaces/' },
  },
  {
    id: 'workspace',
    term: 'Workspace',
    aliases: ['Workspaces', 'Workspace'],
    category: { en: 'Workspace', zh: '工作区' },
    summary: {
      en: 'The composed set of Volumes mounted for one agent invocation: primary Project (or temporary chat tree), optional additional Projects, owner home Profile, environments, and attachments.',
      zh: '单次 Agent 调用所组合挂载的完整存储视图：包含主 Project（或临时对话目录）、可选附加 Project、用户 Profile、依赖环境与附件目录。',
    },
    href: { en: '/en/usage/workflows/workspaces/', zh: '/zh/usage/workflows/workspaces/' },
  },
  {
    id: 'worktree',
    term: 'Worktree',
    aliases: ['Worktrees', 'Worktree'],
    category: { en: 'Workspace', zh: '工作区' },
    summary: {
      en: 'An optional detached Git worktree (`.worktrees/<thread_id>`) created inside a persistent Project Volume (Git 2.48+) when you want a thread isolated from concurrent edits on the main tree.',
      zh: '可选的独立 Git Worktree（位于 Project Volume 内的 `.worktrees/<thread_id>`，需 Git 2.48+），用于在同一 Project 下隔离并发 Thread 的文件改动。',
    },
    href: { en: '/en/usage/workflows/workspaces/', zh: '/zh/usage/workflows/workspaces/' },
  },
  {
    id: 'reh',
    term: 'REH',
    aliases: ['REH'],
    caseSensitive: true,
    category: { en: 'Execution', zh: '执行环境' },
    summary: {
      en: 'VSCodium Remote Extension Host running inside a Habitat. Powers Trunkline remote file browsing, search, Git diff review, managed command RPC, and local IDE connection.',
      zh: '运行在 Habitat 内的 VSCodium Remote Extension Host，为 Trunkline 提供远程文件浏览、全局搜索、Git Diff 审查与受管命令 RPC，并支持本机 IDE 直连。',
    },
    href: { en: '/en/concepts/architecture/habitats-and-volumes/', zh: '/zh/concepts/architecture/habitats-and-volumes/' },
  },
  {
    id: 'srt',
    term: 'SRT',
    aliases: ['SRT'],
    caseSensitive: true,
    category: { en: 'Execution', zh: '执行环境' },
    summary: {
      en: 'Anthropic Sandbox Runtime (`@anthropic-ai/sandbox-runtime`) Habitat provider confining workspace processes with OS-level filesystem and domain rules (currently qualified on macOS).',
      zh: '基于 `@anthropic-ai/sandbox-runtime` 的 Habitat Provider，以系统级沙箱策略限制文件读写与出站域名（目前已在 macOS 上验证可用）。',
    },
    href: { en: '/en/concepts/architecture/habitats-and-volumes/', zh: '/zh/concepts/architecture/habitats-and-volumes/' },
  },
  {
    id: 'sbx',
    term: 'SBX',
    aliases: ['SBX'],
    caseSensitive: true,
    category: { en: 'Execution', zh: '执行环境' },
    summary: {
      en: 'Hosted microVM Habitat provider running one persistent VM per user from an immutable `@sha256` image with proxy-managed credentials and strict separation from host profiles.',
      zh: '托管型 microVM Habitat Provider，基于不可变 `@sha256` 镜像为每位用户运行独立持久 VM，由代理托管凭据并与宿主机 Profile 物理隔离。',
    },
    href: { en: '/en/concepts/architecture/habitats-and-volumes/', zh: '/zh/concepts/architecture/habitats-and-volumes/' },
  },
  {
    id: 'dm',
    term: 'DM',
    aliases: ['Direct Message', 'DMs', 'DM'],
    caseSensitive: true,
    category: { en: 'Conversations', zh: '对话模型' },
    summary: {
      en: 'A private 1:1 chat with the bot. By default (`dm_strategy: continuous` on Lark, Discord, NapCat, Trunkline) messages stay in one continuous session; Slack uses `thread` mode to start a sub-thread per kick.',
      zh: '与机器人的一对一私聊。默认采用 `continuous` 策略（Lark、Discord、NapCat、Trunkline 上连续复用同一会话），而 Slack 采用 `thread` 策略按主题开子线程。',
    },
    href: { en: '/en/usage/workflows/threads/', zh: '/zh/usage/workflows/threads/' },
  },
  {
    id: 'group-chat',
    term: 'Group Chat',
    aliases: ['Group Chats', 'Group Chat', 'Chat Room', 'Chat Rooms'],
    category: { en: 'Conversations', zh: '对话模型' },
    summary: {
      en: 'A shared room where mentioning the bot kicks off an isolated task Thread seeded with a bounded recap of recent room messages. Quoting a previous task message continues or forks that task.',
      zh: '多人共享的群聊空间。`@` 机器人时会带上近期群消息摘要（Recap）开启一条独立任务 Thread；引用回复先前的任务消息则可延续或分叉对应任务。',
    },
    href: { en: '/en/usage/workflows/threads/', zh: '/zh/usage/workflows/threads/' },
  },
  {
    id: 'thread',
    term: 'Thread',
    aliases: ['Threads', 'Thread'],
    category: { en: 'Conversations', zh: '对话模型' },
    summary: {
      en: 'The unit of work and durable chat ledger in Octomate. A Thread has an owner, binds at most one primary Project (plus optional additional Projects), and can host multiple per-agent Conversations.',
      zh: 'Octomate 中的任务与持久化对话账本单元。每条 Thread 有明确的所有者、最多绑定一个主 Project（及可选附加 Project），内部可包含多个不同 Agent 的 Conversation。',
    },
    href: { en: '/en/usage/workflows/threads/', zh: '/zh/usage/workflows/threads/' },
  },
  {
    id: 'conversation',
    term: 'Conversation',
    aliases: ['Conversations', 'Conversation'],
    category: { en: 'Conversations', zh: '对话模型' },
    summary: {
      en: 'One Agent Tentacle’s model message stream and external runtime session (`external_id`, permission mode, effort) inside a Thread.',
      zh: '单条 Thread 内某个 Agent Tentacle 对应的模型消息流与外部运行时会话状态（`external_id`、Permission Mode 与 Effort 配置）。',
    },
    href: { en: '/en/usage/workflows/sessions/', zh: '/zh/usage/workflows/sessions/' },
  },
  {
    id: 'gateway',
    term: 'Gateway',
    aliases: ['Gateway'],
    category: { en: 'Routing', zh: '跨端调度' },
    summary: {
      en: 'Cross-agent and cross-channel orchestration layer providing Teleport, Summon, Scheme, Commission, Whisper, Send, and Inspect.',
      zh: '跨 Agent 与跨 Channel 的任务调度层，提供 Teleport、Summon、Scheme、Commission、Whisper、Send 与 Inspect 能力。',
    },
    href: { en: '/en/usage/workflows/gateway/', zh: '/zh/usage/workflows/gateway/' },
  },
  {
    id: 'teleport',
    term: 'Teleport',
    aliases: ['Teleport'],
    category: { en: 'Routing', zh: '跨端调度' },
    summary: {
      en: 'Forks an active local or private session — carrying its conversation history, model, and permission posture — onto your server Habitat or another private channel to continue asynchronously.',
      zh: '将本机或私密会话连同对话历史、Model 与权限配置完整分叉迁移到 Server Habitat 或另一私密 Channel 异步继续执行，原会话不受影响。',
    },
    href: { en: '/en/usage/workflows/gateway/#teleport', zh: '/zh/usage/workflows/gateway/#teleport' },
  },
  {
    id: 'summon',
    term: 'Summon',
    aliases: ['Summon'],
    category: { en: 'Routing', zh: '跨端调度' },
    summary: {
      en: 'Hands off work to another Agent Tentacle with a curated brief, either in the current Thread or in a fresh destination Thread.',
      zh: '携带整理好的任务简报，在当前 Thread 或目标新 Thread 中唤起另一个 Agent Tentacle 接手或并行工作。',
    },
    href: { en: '/en/usage/workflows/gateway/#summon', zh: '/zh/usage/workflows/gateway/#summon' },
  },
  {
    id: 'scheme',
    term: 'Scheme',
    aliases: ['Scheme'],
    category: { en: 'Routing', zh: '跨端调度' },
    summary: {
      en: 'Moves a shared group-chat topic into a private DM or Trunkline thread with a clean brief so sensitive work stays private.',
      zh: '把群聊中的讨论整理为简报，转入私聊或 Trunkline 私有 Thread 继续处理，避免敏感信息外泄到公共群组。',
    },
    href: { en: '/en/usage/workflows/gateway/#scheme', zh: '/zh/usage/workflows/gateway/#scheme' },
  },
  {
    id: 'commission',
    term: 'Commission',
    aliases: ['Commission'],
    category: { en: 'Routing', zh: '跨端调度' },
    summary: {
      en: 'Non-interactive background delegation (available to Inkling) that assigns another Agent a scoped job, follows up via Whisper, and brings the result back.',
      zh: '非交互式后台委派（供 Inkling 使用）：把子任务交给另一 Agent 静默执行，必要时用 Whisper 追问，并汇总结果返回主对话。',
    },
    href: { en: '/en/usage/workflows/gateway/', zh: '/zh/usage/workflows/gateway/' },
  },
  {
    id: 'whisper',
    term: 'Whisper',
    aliases: ['Whisper'],
    caseSensitive: true,
    category: { en: 'Routing', zh: '跨端调度' },
    summary: {
      en: 'Follow-up turn on an existing Commission (available to Inkling), sending clarification or extra instructions to the delegated Agent without starting a new thread.',
      zh: '面向已有 Commission 的静默追问（供 Inkling 使用）：在原委派会话中继续向被委派 Agent 补充指令或澄清细节，无需另开线程。',
    },
    href: { en: '/en/usage/workflows/gateway/', zh: '/zh/usage/workflows/gateway/' },
  },
  {
    id: 'trunkline',
    term: 'Trunkline',
    aliases: ['Trunkline'],
    category: { en: 'Surface', zh: '交互工作台' },
    summary: {
      en: 'Octomate’s agent-first web workbench: unified Thread timeline, live streaming, approvals, remote Habitat file & Git diff review, inline comments, MCP Apps, Skills, and Settings.',
      zh: 'Octomate 原生 Web 工作台：集统一 Thread 时间线、实时流、审批卡片、远端 Habitat 文件与 Git Diff 审查、行内批注、MCP Apps、Skills 与设置于一体。',
    },
    href: { en: '/en/usage/channels/trunkline/', zh: '/zh/usage/channels/trunkline/' },
  },
  {
    id: 'mcp-proxy',
    term: 'MCP Proxy',
    aliases: ['MCP Proxy'],
    category: { en: 'Tools', zh: '工具代理' },
    summary: {
      en: 'Unified per-user proxy serving installed upstream MCP servers through one endpoint with isolated OAuth tokens, persisted catalogs, ranked tool search, and MCP App callbacks.',
      zh: '按用户隔离的统一 MCP 代理，通过单一端点汇聚已安装的上游 MCP 服务，提供独立 OAuth 令牌管理、持久化目录、排序搜索与 MCP App 回调。',
    },
    href: { en: '/en/usage/workflows/mcp-proxy/', zh: '/zh/usage/workflows/mcp-proxy/' },
  },
  {
    id: 'skill-pack',
    term: 'Skill Pack',
    aliases: ['Skill Packs', 'Skill Pack'],
    category: { en: 'Tools', zh: '工具代理' },
    summary: {
      en: 'A user-owned snapshot of standard Agent Skills (`SKILL.md` + resources) installed from GitHub, Vercel `npx skills add`, ZIP upload, or files and served through Octomate MCP.',
      zh: '归属单个用户的标准 Agent Skills 快照包（含 `SKILL.md` 与附属文件），可从 GitHub、Vercel `npx skills add`、ZIP 或文件安装，经由 Octomate MCP 暴露给 Agent。',
    },
    href: { en: '/en/usage/workflows/skills/', zh: '/zh/usage/workflows/skills/' },
  },
  {
    id: 'artifact',
    term: 'Artifact',
    aliases: ['Artifacts', 'Artifact'],
    category: { en: 'Deliverable', zh: '持久化产物' },
    summary: {
      en: 'An owner-scoped persisted deliverable (`FileArtifact`, `HtmlArtifact`, or interactive `McpAppArtifact`) independent of any single thread, managed via Octomate MCP and rendered in a sandboxed viewer.',
      zh: '归属单个用户的持久化交付物（`FileArtifact`、`HtmlArtifact` 或交互式 `McpAppArtifact`），独立于单条对话存在，可通过 Octomate MCP 增删改查并在隔离沙箱中安全预览。',
    },
    href: { en: '/en/usage/workflows/artifacts/', zh: '/zh/usage/workflows/artifacts/' },
  },
  {
    id: 'mcp-app',
    term: 'MCP App',
    aliases: ['MCP Apps', 'MCP App'],
    category: { en: 'Deliverable', zh: '持久化产物' },
    summary: {
      en: 'An interactive HTML UI returned by an MCP tool (or captured from native Codex/Claude runs), stored as an owned Artifact and rendered inside a sandboxed viewer.',
      zh: '由 MCP 工具返回（或从本地 Codex / Claude 运行中捕获）的交互式 HTML 界面，保存为归属用户的 Artifact 并在沙箱视图中安全渲染。',
    },
    href: { en: '/en/usage/workflows/artifacts/', zh: '/zh/usage/workflows/artifacts/' },
  },
  {
    id: 'tailer',
    term: 'Tailer',
    aliases: ['Tailers', 'Tailer'],
    category: { en: 'Ingestion', zh: '原生采集' },
    summary: {
      en: 'Server-side transcript decoder that consumes byte-offset WebSocket streams from local CLI hooks (`octomate <runtime> tail`), keeping native transcripts read-only.',
      zh: '服务端 Transcript 解码器，接收本机 CLI Hook（`octomate <runtime> tail`）按字节偏移推送的实时流，对本地原始日志全程保持只读。',
    },
    href: { en: '/en/usage/workflows/sessions/', zh: '/zh/usage/workflows/sessions/' },
  },
  {
    id: 'nerve',
    term: 'Nerve',
    aliases: ['Nerves', 'Nerve'],
    category: { en: 'Architecture', zh: '核心架构' },
    summary: {
      en: 'One-way pub/sub bus separating inbound control Signals (`Nerves.signals`) from outbound live event Impulses (`Nerves.events`). Never buffers for absent readers.',
      zh: '单向事件总线，将入站控制 Signal（`Nerves.signals`）与出站实时事件 Impulse（`Nerves.events`）彻底解耦；不为离线读者缓存历史，新读者先读账本再订阅。',
    },
    href: { en: '/en/concepts/architecture/nerve-and-reflex/', zh: '/zh/concepts/architecture/nerve-and-reflex/' },
  },
  {
    id: 'reflex',
    term: 'Reflex',
    aliases: ['Reflex'],
    category: { en: 'Architecture', zh: '核心架构' },
    summary: {
      en: 'The `pydantic-graph` state machine orchestrating every driven and native turn (`Awake` → `Route` → `React` → post-run `Gateway` / deferral handling).',
      zh: '基于 `pydantic-graph` 的核心状态机，统一编排所有驱动式与原生采集轮次（`Awake` → `Route` → `React` → 审批挂起与 `Gateway` 流转）。',
    },
    href: { en: '/en/concepts/architecture/nerve-and-reflex/', zh: '/zh/concepts/architecture/nerve-and-reflex/' },
  },
  {
    id: 'feelers',
    term: 'Feelers',
    aliases: ['Feelers', 'Feeler'],
    category: { en: 'Architecture', zh: '核心架构' },
    summary: {
      en: 'A Channel Tentacle’s modular renderers (`timeline`, `markdown`, `segments`, `approvals`, `ask_questions`, `oauth`, `artifacts`, `status`) driven by Siphon.',
      zh: 'Channel Tentacle 内部按职责拆分的渲染器集合（流式时间线、Markdown、媒体段、审批卡片、提问卡片、OAuth、产物与状态），由 Siphon 顺序驱动。',
    },
    href: { en: '/en/concepts/architecture/siphon-and-feelers/', zh: '/zh/concepts/architecture/siphon-and-feelers/' },
  },
  {
    id: 'siphon',
    term: 'Siphon',
    aliases: ['Siphon'],
    category: { en: 'Architecture', zh: '核心架构' },
    summary: {
      en: 'A Channel Tentacle’s outbound event consumer that drains `Nerves.events` sequentially per thread and dispatches each impulse to its Feelers.',
      zh: 'Channel Tentacle 的出站事件消费器，按 Thread 严格保序消费 `Nerves.events` 中的 Impulse 并分发给对应的 Feelers。',
    },
    href: { en: '/en/concepts/architecture/siphon-and-feelers/', zh: '/zh/concepts/architecture/siphon-and-feelers/' },
  },
  {
    id: 'chromo',
    term: 'Chromo',
    aliases: ['Chromo'],
    category: { en: 'Architecture', zh: '核心架构' },
    summary: {
      en: 'A Channel Tentacle’s pure two-way codec converting platform payloads to/from Octomate’s `MessageEvent` and `MessageSegment` schemas with zero network I/O.',
      zh: 'Channel Tentacle 的纯数据双向编解码器，负责平台载荷与 Octomate `MessageEvent` / `MessageSegment` 之间的转换，不做任何网络 I/O。',
    },
    href: { en: '/en/concepts/protocols/channel/', zh: '/zh/concepts/protocols/channel/' },
  },
  {
    id: 'ink',
    term: 'Ink',
    aliases: ['AgentInk', 'ChannelInk'],
    category: { en: 'Architecture', zh: '核心架构' },
    summary: {
      en: 'The pure transport/SDK client layer (`AgentInk` or `ChannelInk`) owned by a Tentacle — isolated from database managers, permissions, and orchestration policy.',
      zh: 'Tentacle 持有的纯 SDK / 网络传输层（`AgentInk` 或 `ChannelInk`），与数据库 Manager、权限校验及编排策略彻底隔离。',
    },
    href: { en: '/en/concepts/protocols/principles/', zh: '/zh/concepts/protocols/principles/' },
  },
  {
    id: 'native-session',
    term: 'Native Session',
    aliases: ['Native Sessions', 'Native Session', 'Native Turn', 'Native 会话'],
    category: { en: 'Sessions', zh: '会话模式' },
    summary: {
      en: 'An agent session you run locally in your own CLI, app, or IDE — streamed read-only into Trunkline and History via Hooks + Tailer, and eligible to Teleport onto your server.',
      zh: '在本机 CLI、App 或 IDE 中直接运行的原生 Agent 会话，经 Hooks 与 Tailer 只读同步进 Trunkline 与 History，可随时 Teleport 到 Server 继续执行。',
    },
    href: { en: '/en/get-started/core-concepts/#native-vs-driven', zh: '/zh/get-started/core-concepts/#native-与-driven' },
  },
  {
    id: 'driven-session',
    term: 'Driven Session',
    aliases: ['Driven Sessions', 'Driven Session', 'Driven Runs', 'Driven Run', 'Driven Turn', 'Driven 会话'],
    category: { en: 'Sessions', zh: '会话模式' },
    summary: {
      en: 'An agent session launched and controlled by Octomate Server from Trunkline or a chat channel inside an isolated Habitat with live streaming, approval cards, and mid-turn Steer.',
      zh: '由 Octomate Server 响应 Trunkline 或聊天 Channel 自动驱动的会话，运行在服务端隔离 Habitat 中，支持实时流、交互审批卡片与运行中 Steer。',
    },
    href: { en: '/en/get-started/core-concepts/#native-vs-driven', zh: '/zh/get-started/core-concepts/#native-与-driven' },
  },
  {
    id: 'thread-cursor',
    term: 'ThreadCursor',
    aliases: ['ThreadCursor'],
    category: { en: 'Runtime', zh: '核心运行时' },
    summary: {
      en: 'Per-thread reading pointers (`position` accepted by the agent vs `target` requested by the owner) that power mid-turn Steering (`NudgeSignal`) and automatic next-turn follow-ups.',
      zh: '每条 Thread 维护的一对读游标（Agent 已受理的 `position` 与用户要求读取的 `target`），支撑运行中 Steer（`NudgeSignal`）与轮次结束后自动衔接未读补充。',
    },
    href: { en: '/en/concepts/architecture/nerve-and-reflex/', zh: '/zh/concepts/architecture/nerve-and-reflex/' },
  },
];

export const GLOSSARY_BY_ID = Object.fromEntries(GLOSSARY.map((item) => [item.id, item]));
