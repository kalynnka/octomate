---
title: Vocabulary
description: Complete glossary of Octomate domain and architecture terms used across the codebase and documentation.
---

This reference collects every Octomate domain and architecture term. On guide pages across this site, hovering or focusing any dotted-underlined term displays a quick summary from the same glossary.

## User-facing & domain terms

| Term | Meaning |
|---|---|
| `Octomate` | The core server coordinator owning all connected `Tentacle`s and shared domain `Manager`s |
| `Tentacle` | A lifecycle-managed integration owned by core: an `AgentTentacle`, `ChannelTentacle`, or `McpTentacle` |
| `Inkling` | Octomate's built-in fallback `AgentTentacle` powered by `pydantic-ai-harness`, running in-process with any configured model provider without an external CLI harness (unrelated to the open-source model of the same name) |
| `Native Session` | An agent session you run directly in your local CLI, app, or IDE, observed read-only via Hooks + `Tailer` into `Trunkline` and `History` and eligible for `Teleport` |
| `Driven Session` | An agent session launched and controlled by Octomate Server from `Trunkline` or a chat channel inside an isolated `Habitat` with approvals and mid-turn `Steer` |
| `DM` | Private 1:1 chat with the bot. Defaults to `dm_strategy: "continuous"` (single continuous session on Lark, Discord, NapCat, Trunkline); Slack uses `"thread"` |
| `Group Chat` | Shared multi-person chat room where `@`-mentioning the bot kicks off an isolated task `Thread` seeded with a bounded room recap (`ChatRecapConfig`) |
| `Thread` | The durable unit of work and chat ledger belonging to a registered owner, optionally bound to one primary `Project` (plus additional projects) |
| `Conversation` | One `AgentTentacle`'s model message stream and external runtime session (`external_id`, permission mode, effort) inside a `Thread` |
| `Habitat` | User-scoped execution environment (`native`, `srt`, `sbx`) providing sandboxed execution over mounted `Volume`s plus `REH` and `SSH` access |
| `Volume` | Persistent owner-scoped directory under `.octomate/volumes/<owner_id>/` (`projects/`, `tree/`, `environments/`, `attachments/`, `profiles/<provider>/`) |
| `Profile` | Either a habitat-specific credential home (`profiles/<provider>/`) isolated across Habitat providers with `protected_paths`, or a linked IM channel identity |
| `Project` | A user-owned named persistent `Volume` created in `Trunkline` or via `projects_create` / `projects_promote` |
| `Workspace` | The composed set of `Volume`s mounted for one invocation (primary `Project` or temporary `tree`, optional additional projects, `environments`, `attachments`, `Profile`) |
| `Worktree` | An optional detached Git worktree (`.worktrees/<thread_id>`) created inside a persistent `Project` volume (Git 2.48+) to isolate concurrent threads |
| `REH` | VSCodium Remote Extension Host (`1.143.17232+`) inside a `Habitat` powering `Trunkline` file browsing, search, Git diffs, and managed command RPC |
| `Habitat SSH` | Authenticated OpenSSH tunnel (`octomate login --ssh`) over WebSocket (`/api/threads/{thread}/workspace/ssh`) for direct terminal or IDE Remote-SSH access |
| `Trunkline` | Octomate's agent-first web workbench (unified timeline, approvals, file explorer, text search, Git diff & inline comments, Projects, Skills, Artifacts, Settings) |
| `Gateway` | Cross-agent & cross-channel orchestration layer (`inspect`, `summon`, `teleport`, `scheme`, `commission`, `whisper`, `send`) |
| `MCP Proxy` | Unified per-user proxy serving installed upstream MCP servers with isolated OAuth tokens, persisted catalogs, ranked `mcp_search_tools`, and MCP App callbacks |
| `Skill Pack` | User-owned snapshot of standard Agent Skills (`SKILL.md` + files) installed from GitHub, Vercel `npx skills add`, ZIP, or files and served via Octomate MCP |
| `Artifact` | Owner-scoped persisted deliverable (`FileArtifact`, `HtmlArtifact`, or interactive `McpAppArtifact`) with CRUD & metadata search over MCP |
| `MCP App` | Interactive HTML UI returned by an MCP tool (or captured from native Codex/Claude runs) and rendered inside a sandboxed viewer |

## Internal architecture terms

| Term | Meaning |
|---|---|
| `AgentInk` | Upstream SDK/protocol transport owned by an `AgentTentacle` (isolated from DB & policy) |
| `Chromo` | A channel's pure two-way codec converting platform payloads to/from core `MessageEvent` and `MessageSegment` schemas |
| `ChannelInk` | A channel's platform API client (send, edit, file download/upload, open DM, suggest/list/prepare addresses) |
| `Feeler` | A channel's view renderer (`timeline`, `markdown`, `segments`, `artifacts`, `approvals`, `ask_questions`, `oauth`, `status`) |
| `Siphon` | A channel's outbound consumer draining `Nerves.events` sequentially per thread through its `Feelers` |
| `Nerve` | A one-way event bus: `Nerves.signals` carries inbound `Signal`s to agents; `Nerves.events` broadcasts outbound `Impulse`s |
| `Signal` | Inbound envelope targeting an `AgentTentacle` or active `InvocationTopic` (`DrivenAwakeSignal`, `NativeAwakeSignal`, `NudgeSignal`, `AsleepSignal`, `CommandSignal`, `DeferredActionBatchResponse`, `ContinueSignal`, `SummonSignal`, `GatewaySignal`) |
| `ThreadCursor` | Separate per-thread reading pointers (`position` accepted by the agent vs `target` requested by the owner) backing mid-turn `Steer` and queued follow-up turns |
| `Impulse` | One outbound event carrying the address or topic (`ChannelTopic`, `ThreadTopic`, `UserTopic`) where it occurred |
| `Kick` | Dispatching an awake signal to start or resume a `Reflex` |
| `Sensing` | An `AgentTentacle`'s background loop receiving inbound signals, routing live answers/interruptions, and running reflexes |
| `Reflex` | The `pydantic-graph` state machine unifying driven (`Awake`) and native (`React`) turn lifecycles |
| `Invocation` | One execution handle bound to a `Habitat`, `Workspace`, and cooperative `Interruption` control |
| `Tailer` | Server-side transcript decoder assembling native client WebSocket streams (`octomate <runtime> tail`) into recorded turns without modifying local logs |
| `Route` | One `(agent, model)` pair reachable on a channel, paired with runtime-discovered `ModelMeta` (description and supported `efforts`) |
| `Spill` | Oversized tool output stored in SQLite (`tool_output_spills`) with a preview and lossless read-back handle (`read_tool_result`) |
| `Segment` | Typed piece of rich message content (text, markdown, mention, image, file, card, quote) |
| `Surface` | Where a thread sits: itself (continuous DM / flat thread) or the parent group chat room it opened from |
| `Client API` | HTTP + WebSocket interface (currently `/api/trunkline/...`, evolving into a shared multi-client API) |
