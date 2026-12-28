---
title: Agent Tentacle Protocol
description: Normative contract for AgentTentacle and AgentInk, including the 13-area capability checklist and standard capability matrix.
---

This document defines the normative contract every `AgentTentacle` must satisfy. Read [Tentacle Principles](/en/concepts/protocols/principles/) first, and use [Build an Agent Tentacle](/en/extend/guides/agent-tentacle/) for the minimal runnable skeleton.

## Core class split (`AgentInk`, `AgentTentacle`, `AgentSiphon`, and Traits)

- **`AgentInk` (`octomate.tentacles.agent.AgentInk`)** — owns upstream SDK/protocol I/O, client lifecycle (`__aenter__`/`__aexit__`), option presets, raw stream iteration, native command RPCs, and external session copy/relocation. Never imports managers, approval policy, or channel code.
- **`AgentTentacle[AgentOutputT, AgentDepsT: AgentDeps]` (`octomate.tentacles.agent.AgentTentacle`)** — concrete `pydantic-ai`-shaped facade providing `run()`, `run_stream_events()`, `subagent_run()`, template lifecycle (`__aenter__`/`__aexit__` around `prepare()`/`teardown()`), permission persistence, and command hooks. Receives host managers through its frozen `deps: AgentDepsT` (`octomate.managers`).
- **`AgentSiphon` (`octomate.tentacles.agent.AgentSiphon`)** — symmetric counterpart to channel `Siphon`: subscribes to `Nerves.signals`, supervises `Reflex` tasks, and routes `AsleepSignal` and live deferral responses without coupling `AgentTentacle` to the reflex graph.
- **Opt-in traits (`octomate.tentacles.agent.traits`)** — compose extra runtime capabilities onto concrete agents without bloating the base contract:
  - `DrivingTrait`: live deferral `pendings`, `await_human()`, detached-observer `observe_run()`, `driving()` session exclusion, and `relocate_session()`.
  - `NativeTrait`: `hook_router`, `transcript_router`, `observing()`, `authorize_native_session()`, and shared WebSocket `stream_session()` → `stream_attached()` handshake.
  - `TranscriptTrait`: `read_fork_transcript()` and `fork_transcript()` for importing uploaded native history into a driven session.

### Required & hook methods

| Method | Owner | Contract |
|---|---|---|
| `discover_models()` | `AgentTentacle` | Populate routes via `self.deps.providers.register_models(self.id, catalog)` during `prepare()` before channels open |
| `stream_turn(user_prompt=None, *, output_type=None, **options)` | `AgentTentacle` | Abstract turn hook receiving `Unpack[RunOptions[AgentDepsT]]`; returns a `ReactEventStream` yielding core `StreamEvents` and terminating in `AgentRunResultEvent`. Concrete `run()` and `run_stream_events()` delegate here |
| `prepare()` / `teardown()` | `AgentTentacle` | *(Optional)* Startup and shutdown hooks invoked by the base `__aenter__` / `__aexit__` template around `AgentInk` and `AgentSiphon` |
| `apply_permission_mode(conversation, mode)` | `AgentTentacle` | *(Optional)* Apply a persisted permission mode change to a live runtime session when supported; called by `set_permission_mode(...)` |
| `steer(invocation, prompt)` | `AgentTentacle` | *(Optional)* Accept a mid-turn follow-up prompt into the running invocation and return `True`; defaults to `False` so `Reflex` queues unread messages on `ThreadCursor` for the next turn |
| `fork_session` / `relocate_session` | `AgentInk` | Copy or relocate an external session independently, or set `supports_session_fork = False` honestly |

## 13-area Agent Capability Checklist

Every production `AgentTentacle` must be designed and reviewed against all 13 areas — either implementing the contract cleanly or declaring unavailability honestly:

| # | Area | Required invariant |
|---|---|---|
| 1 | **Registration & Config** | Discriminated `AgentConfig` variant in `octomate/config/tentacles.py` (with `singleton` controlling whether `id` must match `type`); lazy import in `octomate/app.py` passing `deps=octomate.managers` |
| 2 | **Lifecycle & `AgentInk`** | Implement `AgentInk.__aenter__` / `__aexit__` and optional `prepare()` / `teardown()` hooks; let `AgentTentacle.__aenter__` / `__aexit__` enter `ink`, run `prepare()`, start `AgentSiphon`, and tear down in reverse order |
| 3 | **Habitats & Volumes** | Launch subprocesses inside `invocation.habitat`; resolve paths inside habitat; never assume core host FS |
| 4 | **Sessions & Forks** | Persist native session ID before first turn; support independent `fork_session` + `relocate_session` or declare `supports_session_fork = False` on `AgentInk` |
| 5 | **Events & Content** | Implement `stream_turn(...)` emitting typed `StreamEvents` (text deltas, thinking, tool calls/results, todos, artifacts, final `AgentRunResultEvent`) |
| 6 | **MCP & Credentials** | Isolate inherited host hooks/plugins/MCPs on driven runs; mount Octomate MCP with caller identity; keep secrets out of `shared/home/` |
| 7 | **Approvals & Permissions** | Bridge tool approvals and questions via `DrivingTrait.await_human` and typed action batches; respect `interactive=False` for commissioned runs |
| 8 | **Interruption & Steering** | Honor `invocation.interruption` cooperatively via native cancel/token and settle stream/persistence cleanly; optionally override `steer(invocation, prompt)` for mid-turn follow-up injection |
| 9 | **Model Discovery & Metadata** | Key routes as `<provider>:<model>`; report runtime `ModelMeta` (description and supported native `efforts`) via `self.deps.providers.register_models(self.id, catalog)` |
| 10 | **Commands & Skills** | Implement `probe_commands` and `execute_command` using typed `CommandDescriptor`s; never fall back to sending unknown slash commands as chat text |
| 11 | **Native Ingest & Tailers** | Compose `NativeTrait` (and `TranscriptTrait` when supporting transcript fork); authenticate hook/WebSocket routes with `hook_guard` (`hooks` scope); record `ExternalAgentRun` byte offsets & runtime turn IDs for deduplication |
| 12 | **Compaction & Subagents** | Preserve visible Octomate ledger across runtime compaction; map subagents to child conversations via `subagent_run` |
| 13 | **Persistence & Diagnostics** | All DB writes via `self.deps` managers; claim vendor loggers (`log_names`), set `brand_color`, propagate trace context when `instrument: true` |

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
