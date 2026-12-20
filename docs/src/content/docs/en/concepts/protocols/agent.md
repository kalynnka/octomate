---
title: Agent Tentacle Protocol
description: Normative contract for AgentTentacle and AgentInk, including the 13-area capability checklist and standard capability matrix.
---

This document defines the normative contract every `AgentTentacle` must satisfy. Read [Tentacle Principles](/en/concepts/protocols/principles/) first, and use [Build an Agent Tentacle](/en/extend/guides/agent-tentacle/) for the minimal runnable skeleton.

## Core class split (`AgentInk` vs `AgentTentacle`)

- **`AgentInk` (`octomate.tentacles.agent.AgentInk`)** — owns upstream SDK/protocol I/O, client lifecycle, raw stream iteration, native command invocation, and external session copy/relocation. Never imports managers, approval policy, or channel code.
- **`AgentTentacle` (`octomate.tentacles.agent.AgentTentacle`)** — owns signal sensing (`Nerves.signals`), `Reflex` graph execution, database persistence via injected managers, approval/question bridging, and model/command catalog exposure.

### Required methods

| Method | Owner | Contract |
|---|---|---|
| `discover_models()` | `AgentTentacle` | Populate routes via `set_model_catalog(models, model_meta)` during `__aenter__` before channels open |
| `run(...)` | `AgentTentacle` | Execute one turn (`user_prompt` **or** `deferred_tool_results`, never both) and return `AgentRunResult` |
| `run_stream_events(...)` | `AgentTentacle` | Return a `ReactEventStream` yielding core `StreamEvents` and terminating in `AgentRunResultEvent` |
| `set_permission_mode(...)` | `AgentTentacle` | Validate and persist permission mode changes, applying live when supported |
| `steer(invocation, prompt)` | `AgentTentacle` | *(Optional)* Accept a mid-turn follow-up prompt into the running invocation and return `True`; defaults to `False` so `Reflex` queues unread messages on `ThreadCursor` for the next turn |
| `fork_session` / `relocate_session` | `AgentInk` | Copy or relocate an external session independently, or set `supports_session_fork = False` honestly |

## 13-area Agent Capability Checklist

Every production `AgentTentacle` must be designed and reviewed against all 13 areas — either implementing the contract cleanly or declaring unavailability honestly:

| # | Area | Required invariant |
|---|---|---|
| 1 | **Registration & Config** | Discriminated `AgentConfig` variant in `octomate/config/tentacles.py`; lazy import in `octomate/app.py` |
| 2 | **Lifecycle & `AgentInk`** | Enter/exit `super().__aenter__` / `super().__aexit__`; drain active reflexes before closing `AgentInk` |
| 3 | **Habitats & Volumes** | Launch subprocesses inside `invocation.habitat`; resolve paths inside habitat; never assume core host FS |
| 4 | **Sessions & Forks** | Persist native session ID before first turn; support independent `fork_session` + `relocate_session` or declare `supports_session_fork = False` |
| 5 | **Events & Content** | Emit typed `StreamEvents` (text deltas, thinking, tool calls/results, todos, artifacts, final `AgentRunResultEvent`) |
| 6 | **MCP & Credentials** | Isolate inherited host hooks/plugins/MCPs on driven runs; mount Octomate MCP with caller identity; keep secrets out of `shared/home/` |
| 7 | **Approvals & Permissions** | Bridge tool approvals and questions via typed action batches; respect `interactive=False` for commissioned runs |
| 8 | **Interruption & Steering** | Honor `invocation.interruption` cooperatively via native cancel/token and settle stream/persistence cleanly; optionally override `steer(invocation, prompt)` for mid-turn follow-up injection |
| 9 | **Model Discovery & Metadata** | Key routes as `<provider>:<model>`; report runtime `ModelMeta` (description and supported native `efforts`) via `set_model_catalog(models, model_meta)` |
| 10 | **Commands & Skills** | Implement `probe_commands` and `execute_command` using typed `CommandDescriptor`s; never fall back to sending unknown slash commands as chat text |
| 11 | **Native Ingest & Tailers** | Authenticate hook/WebSocket routes with `hook_guard` (`hooks` scope); record `ExternalAgentRun` byte offsets & runtime turn IDs for deduplication |
| 12 | **Compaction & Subagents** | Preserve visible Octomate ledger across runtime compaction; map subagents to child conversations via `subagent_run` |
| 13 | **Persistence & Diagnostics** | All DB writes via managers; claim vendor loggers (`log_names`), set `brand_color`, propagate trace context when `instrument: true` |

## Capability Matrix template

Document every new agent's support level honestly on its `Usage → Agents` page using this table:

| Capability | Status (`Yes` / `Partial` / `No`) | Notes |
|---|---|---|
| Driven streaming, thinking & mid-turn `Steer` | | Live mid-turn injection vs queued next-turn via `ThreadCursor` |
| Interactive approvals & questions | | Live (in-process) vs durable (`resume`) |
| Habitats (`native` / `SRT` / `SBX`) | | Credential isolation model |
| Independent session fork (`Teleport` / `/fork`) | | |
| Runtime commands & skills | | |
| Native hooks, tailer & turn deduplication | | |
| Subagents & task checklists | | |
| Artifacts / HTML visualizations / MCP Apps | | |

Deep-dives: [Agent Commands & Skills](/en/extend/deep-dives/agent-commands/), [Native Hooks & Tailers](/en/extend/deep-dives/native-ingest/), [Sessions, Compaction & Subagents](/en/extend/deep-dives/agent-sessions/). API: [API Reference → Base Contracts](/en/api/tentacles/base/).
