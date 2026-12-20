---
title: Nerve & Reflex
description: How Octomate's two one-way nerves and pydantic-graph Reflex state machine coordinate driven turns, native ingestion, mid-turn steering, commands, deferrals, and handoffs.
---

Octomate separates **transporting work** from **executing work** using two one-way nerves (`octomate/nerve.py`) and one typed `pydantic-graph` state machine (`octomate/reflex/`). The receiving `AgentTentacle` owns every reflex that executes on its behalf.

## Two one-way nerves

- **`Nerves.signals` (inbound):** delivers `Signal` envelopes (`DrivenAwakeSignal`, `NativeAwakeSignal`, `CommandSignal`, `GatewaySignal`, `SummonSignal`, `ContinueSignal`, `DeferredActionBatchResponse`, `NudgeSignal`, `AsleepSignal`) from core, channels, or the HTTP API to the owning `AgentTentacle` or active `InvocationTopic`.
- **`Nerves.events` (outbound):** broadcasts `Impulse` events from active runs and native `Tailer`s to any subscriber watching a channel, thread, or user topic.

**Strict invariants:**
1. Nothing is ever answered over a nerve — what an agent does with a signal appears in the database ledger and on `Nerves.events`.
2. Nothing is buffered for absent readers — late readers (such as opening an active thread in `Trunkline`) hydrate from the ledger first, then subscribe live.
3. Publishing knows nothing of readers, and no channel is driven through a nerve — channels subscribe to `Nerves.events` via their `Siphon`.

## Driven vs native turns

- **Driven turn:** an incoming message, command, or Gateway spell wakes the receiving agent tentacle over `Nerves.signals`. `Awake` establishes source context, `Route` selects the agent and model, and `React` starts the run inside a `Habitat`.
- **Native turn:** work started in a local CLI or IDE streams through a provider `Tailer`. For live turns, the tentacle calls `sense` with a `NativeAwakeSignal` and the attached live event stream. `Reflex` checks thread ownership and enters `React` directly to observe the external session without starting another invocation or preparing a workspace. Historical uploads or replays record history without waking the thread.

Both routes share the same active reflex registry and publish identical event shapes on `Nerves.events`, so `Trunkline` follows driven and native turns seamlessly.

## The Reflex graph

Each node's `run` return type annotation declares its valid successors — the graph builder compiles transitions directly from those types:

```mermaid
flowchart TD
    Producer(["Signal Producer"]) --> Signals["Nerves.signals"]
    Signals --> Sensing["AgentTentacle Sensing"]
    Upload(["Native Transcript Upload"]) --> Tailer["Provider Tailer"]
    Tailer -->|Replay| Replay["Record history only"]
    Tailer -->|Live turn| Sensing

    Sensing -->|Driven entry| Awake
    Sensing -->|Native stream| React
    Sensing -->|Live batch answer| Live["Deliver to parked request"]
    Sensing -->|AsleepSignal| Interrupt["Request Interruption"]

    Awake -->|Busy thread follow-up| Nudge["Advance ThreadCursor & NudgeSignal"]
    Nudge -.->|InvocationTopic| React
    Awake -->|User message / ACP| Route
    Awake -->|Explicit command| Command
    Awake -->|Resume batch| ResumeDeferred
    Awake -->|Native scheme| Scheme
    Awake -->|Thread summon| Summon
    Awake -->|Independent summon| React
    Awake -->|Thread teleport| Teleport

    Route --> React
    React -->|Pending cursor messages| React
    React -->|Handoff to other agent| Signals
    React -->|summon| Summon
    React -->|scheme| Scheme
    React -->|teleport| Teleport
    React -->|Suspended batch| Deferred(["End: Suspended"])
    React -->|Result| Done(["End: Done"])

    Command -->|Direct outcome / run| Done
    Command -->|summon / scheme / teleport| Summon
    Command -->|Suspended batch| Deferred

    Summon --> React
    Scheme --> React
    Teleport -->|Bound or continue| React
    Teleport -->|New thread, wait| Done
    ResumeDeferred -->|Incomplete| Deferred
    ResumeDeferred -->|Resolved answers| React
```

## Node-by-node walkthrough

- **`Awake`** — resolves the incoming signal once into `ReflexState` and applies admission policy:
  - Routes a regular chat message or ACP turn to `Route`, an explicit slash command to `Command`, a resolved `resume`-mode batch to `ResumeDeferred`, a native `Scheme` spell to `Scheme`, thread operations directly to `Summon` or `Teleport`, and independent `Summon` work (with its own newly created ledger and optional `Project`) straight to `React` while the source thread keeps running.
  - On an **already-awake thread**, a follow-up `DrivenAwakeSignal` (that does not open a new task) advances `ThreadCursor.target` to the newly persisted message and dispatches a `NudgeSignal` to the active invocation instead of starting a second reflex.
- **`Route`** — decides `(agent, model)` deterministically without a separate triage LLM call: explicit caller choice → pinned handoff owner → channel default agent. A group's main room is never pinned so one exchange cannot capture all future group messages.
- **`React`** — consumes one turn's event stream (driven or live native tailer):
  - On the driven route, prepares the user's `Habitat`, capabilities, and Gateway session, advances `ThreadCursor.position` once the run signals `RunReadyEvent` (or completes), opens a steering listener on `InvocationTopic`, and hands off to another agent over `Nerves.signals` if `Route` or Gateway selects one.
  - On the native route, commits the run and message bindings before publishing completion; if a live native turn casts `Scheme` or `Teleport` over MCP, the reflex handles it while the upload continues so the external agent gets its tool response immediately.
  - After a clean driven completion, checks for any remaining unread messages between `ThreadCursor.position` and `ThreadCursor.target` and loops back into `React` automatically.
- **`Command`** — executes an explicit runtime command directly, bypassing `Route` and chat prompt assembly. Runs under the command manager's turn guard, commits an idempotent `ThreadCommand` receipt before runtime dispatch (preventing duplicate execution on retries), and either emits direct feedback (`CommandResult` / `CommandError`) or streams a command-initiated model run through the exact same invocation. Command receipts stay visible in history but are omitted from pending chat prompts without advancing `ThreadCursor`.
- **`Summon`** — hands ownership of the current thread to another agent with a brief and re-enters `React`. (`React` records the append-only handoff for both in-place transfers and independent summoned threads.)
- **`Scheme`** — opens the caller's private DM surface on the target channel, resolves who owns that DM (or falls back to that channel's default agent), and re-enters `React` with the curated brief.
- **`Teleport`** — opens a fresh thread at the validated destination, forks conversation messages into it, carries the source thread's `Project` and workspace snapshot (or binds a requested project to a projectless thread), relocates the agent session, and re-enters `React` when continuation or a prompt was requested. Native teleports validate the transcript before creating or announcing any destination.
- **`ResumeDeferred`** — rebuilds context from a persisted `resume`-mode batch, locates the thread through the conversation, restores the caller's profile and capabilities, and re-enters `React` with the human's answers as tool results.

## Mid-turn Steering and `ThreadCursor`

Each thread maintains a `ThreadCursor` row (`thread_cursors`) splitting two pointers:

- **`position`** — ID of the last message accepted by the running agent.
- **`target`** — ID of the last message the owner asked the agent to read (inclusive).

When a follow-up arrives while a thread is awake:
1. `Awake.admit()` advances `ThreadCursor.target` and waits until the active invocation is ready (`RunReadyEvent`) or asleep, then sends a `NudgeSignal` to `InvocationTopic(invocation.id)`.
2. `React.steer()` reads pending messages between `position` and `target`, stages any attached files into the habitat, and calls `await agent.steer(invocation, prompt)`:
   - If the runtime accepts live steering (currently `Codex` via `turn.steer`), `position` advances immediately to the injected message.
   - If the runtime returns `False` (`Claude Code`, `Inkling`, `DeepSeek`, `ACP`), `position` remains untouched and `React` automatically runs all unread messages as the next turn as soon as the current turn completes cleanly.

## Publishing, not presenting

The graph draws nothing directly; it writes to the database **before** publishing on `Nerves.events`:

- `reflex_awake` and `reflex_asleep` always bracket a kick (with `reflex_asleep` guaranteed in `finally`).
- `run_started` and `run_ended` bracket every individual agent run inside a kick (a single kick may span multiple runs, such as a summon or teleport continuation).
- Every persisted reply, handoff notice, and send carries its ledger row ID in the outbound event so the channel's `Siphon` can record the rendered platform message ID back onto that row. A rendering error in a channel can never fail the agent turn.
- Events fan out both to the thread where the run happens **and** to the kick's origin thread so `Trunkline` can follow a kick across a handoff — while private deliveries (DM sends and OAuth authorization links) publish **only** where they land.

## Suspending, resuming, and interrupting

- **`live` vs `resume` batches:** When a run produces deferred tool requests (approvals or questions), the suspender persists a typed batch and publishes it on the run's stream. Subprocess harnesses (`Claude Code`, `Codex`, `DeepSeek`, `ACP`) park in memory (`live` mode); sensing delivers the `DeferredActionBatchResponse` straight to the waiting call, and a late answer after restart fails cleanly instead of launching a duplicate run. `Inkling` suspends the graph (`resume` mode), so answers return through `ResumeDeferred` even after a server restart.
- **`Inkling`'s inner turn graph:** Inside a single turn, `Inkling` runs a smaller graph (start/resume → run agent → resolve deferrals) that first evaluates the conversation's permission posture (`dontAsk` / `bypassPermissions`) in process before suspending remaining items for a human.
- **`AsleepSignal` (interruption):** Delivered directly to the active invocation's cooperative `Interruption` control (not a graph node), retaining a stop even if requested before the harness finishes starting. On native turns, interruption only stops observation without killing the user's local process.
- **Single-process ownership:** One reflex runs per thread at a time, guarded by an in-memory registry (`active_reflexes`) — the main reason deployments stay at one instance per database today.

See [API Reference → Nerve & Events](/en/api/nerve/) and [API Reference → Reflex Graph](/en/api/reflex/).
