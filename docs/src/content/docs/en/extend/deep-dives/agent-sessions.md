---
title: Sessions, Compaction & Subagents
description: Managing agent session lifecycles — cooperative interruption with AsleepSignal, AgentInk forking and relocation, context compaction, and child subagent conversations.
---

Beyond running a single turn, a production `AgentTentacle` must interrupt cleanly without corrupting its session, fork or relocate sessions across habitats during `Gateway` operations, survive runtime context compaction, and keep child subagent runs isolated.

## 1. Cooperative interruption (`AsleepSignal` & `Interruption`)

`AgentSiphon.sense` receives `AsleepSignal` (addressed by `ThreadKey` or `invocation_id`) even while a `Reflex` is actively running, because `AgentSiphon.sensing` runs independently of the reflex task:

- **Acquire an invocation through `InvocationManager` (`self.deps.invocations`):** acquires the run's `Workspace` through `WorkspaceManager.acquire` (composing its volumes and `Habitat`) and registers the invocation's `Interruption` control.
- **Honor `Interruption` cooperatively:** attach your runtime's native stop hook (e.g., SDK cancel/interrupt call or cooperative cancellation token) to the `Interruption` control so `await control.request()` stops the runtime cleanly.
- **Persist terminal state before exiting:** when interrupted by a user, keep collecting and persisting the terminal run state (`record_agent_run`) before reporting `RunInterrupted`, so the exact same conversation remains resumable on the next turn.
- **Keep shutdown distinct from user interruption:** `AgentTentacle.__aexit__` exits `AgentSiphon` first (setting `self.closing = True`, cancelling and draining active reflex tasks), awaits any detached `DrivingTrait.run_tasks`, calls `teardown()`, exits `self.ink`, cancels any remaining `DrivingTrait.pendings`, and invalidates cached commands — so `self.ink` stays open until active reflexes finish flushing.

### Observer detachment (`DrivingTrait.observe_run`)

If your harness continues finalizing notifications or writing session state briefly after a caller stops reading the event stream, compose `DrivingTrait` and wrap the generator with `self.observe_run(events)`. `AgentTentacle.__aexit__` automatically awaits `self.run_tasks` during shutdown, keeping enclosing gateway and habitat resources open until the collector finishes.

## 2. Session forking & relocation (`AgentInk`)

External session operations belong on your `AgentInk` subclass so shared callers (`Gateway`, `Teleport`, `Summon`) can invoke them without coupling to conversation persistence:

| Method / Flag | Behavior |
|---|---|
| `supports_session_fork: ClassVar[bool] = True` | Set to `False` if the runtime cannot create independent history forks (as `AcpInk` and `DeepseekInk` do). |
| `fork_session(session_id, *, cwd, habitat, home=None, env=None) -> str \| None` | Create an **independent** copy of the runtime's session inside the destination `habitat` and return the new external session ID. Mutating the fork must never mutate the source session. |
| `relocate_session(session_id, *, cwd, habitat) -> None` | Move or re-index workspace-keyed session storage when a workspace path changes; runtimes with global session IDs keep the default no-op. |

When Octomate owns the full message history in SQLite (as with `Inkling`), use `AgentInk()` directly — `fork_session` returns `None` and Octomate clones the ledger rows itself.

### Host-side vs habitat-side session files

Never copy session files by accessing the host filesystem directly from core when the destination runs inside a `Habitat`. Place forked session state inside the destination `habitat` through its `REH` or storage interface so `SRT` and `SBX` habitats both work identically.

## 3. Runtime compaction

Native harnesses (`Claude Code`, `Codex`, `DeepSeek`) periodically compact their internal context window to stay within model limits:

- **Octomate's ledger stays append-only:** runtime compaction shrinks the harness's prompt context, never Octomate's durable `Conversation` history in SQLite. Users always retain full scrollable history in `Trunkline` and searchable `History`.
- **Keep `external_id` current:** if compaction or fork produces a new upstream session identifier, persist the updated `external_id` through `ConversationManager` before ending the turn.
- **Avoid double-compacting:** do not replay Octomate's full SQLite history back into a harness that already manages its own `external_id` session state.

## 4. Subagent runs (`subagent_run`)

When a runtime spawns internal child agents (such as subagent tool calls in `Claude Code` or `Inkling`):

- Create or resolve a child `Conversation` via `ConversationManager.ensure(..., subagent_id=..., parent_conversation_id=conversation.id)`.
- Record child turns under the child conversation so parent timeline streaming, token accounting, and transcript uploads (`/hooks/<agent_id>/transcripts/{conversation_id}/offsets`) stay strictly separated.
- Subagent conversations are **never** direct command execution targets (`CommandManager.validate` explicitly rejects them).

See [API Reference: Base Contracts](/en/api/tentacles/base/) and [API Reference: Habitat Managers](/en/api/habitats/managers/).
