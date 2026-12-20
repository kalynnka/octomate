---
title: Native Hooks & Tailers
description: Ingesting local CLI sessions into Octomate — hook_guard, native Thread registration, TranscriptState.next_turn, ExternalAgentRun offsets, and native-history Teleport.
---

When users run an agent CLI directly in their own terminal (`Claude Code`, `Codex`, `DeepSeek`), Octomate can still observe every turn, build searchable `History`, stream live activity into `Trunkline`, and `Teleport` the local session onto a server `Habitat` — without altering the runtime's own transcript files.

## 1. Routes and authorization

Expose your runtime's hook endpoints from `AgentTentacle.hook_router` (returned alongside `transcript_router` by `routers()`):

- Guard every hook and WebSocket endpoint with `hook_guard` (requiring the `hooks` API key scope) and resolve attribution with `hook_sender(..., self.id)`.
- Authorize every session before altering state with `await self.authorize_native_session(session_id, sender, cwd=...)`, which calls `ThreadManager.ensure(..., native=True, owner_id=sender.user_id)`.
- Reuse the **same configured agent ID** (`self.id`) for both driven and native sessions — the `native=True` flag on the `Thread` row preserves the distinction independently of the agent ID.

## 2. Transcript streaming & `TranscriptState.next_turn`

After validating the WebSocket stream hello (including wire protocol version compatibility) and resolving the sender, construct the native `ChannelAddress` and hold `self.driving(hello.session_id, native=True)` alongside an open `Nerves.events` publisher for the lifetime of the connection:

```python
address = ChannelAddress(
    channel_tentacle_id=self.id,
    chat_type="thread",
    chat_id=hello.session_id,
    user_id=sender.channel_user_id,
)
async with (
    self.driving(hello.session_id, native=True),
    self.nerve.publish(address) as impulses,
):
    await self.stream_attached(websocket, hello, sender, address, impulses)
```

Inside `stream_attached`, feed the tailer's event generator into `TranscriptState.next_turn(source)`:

```python
while not self.closing and (turn := await state.next_turn(source)):
    await self.sense(state.awake_signal, source=turn)
```

Why this loop matters:

- **Silent replay:** already-committed turns are replayed quietly through the connection publisher without waking a `Reflex` or notifying channels. An idle socket leaves the thread asleep.
- **One live turn at a time:** each unfinished/live turn wakes a **native `Reflex`** (`self.sense(state.awake_signal, source=turn)`). Wait for that turn to settle before reading the next turn from the same stream.
- **Disconnect ≠ completion:** a WebSocket drop provides no proof that the local CLI finished. Never emit a settlement event until the tailer commits the turn and binds its ledger rows.

## 3. Tailer & `ExternalAgentRun` bookkeeping

Keep all runtime-specific parsing, turn boundaries, and cursor math inside your tailer:

- Decode transcript lines into the **exact same `StreamEvents`** a driven run produces so `Trunkline`, `Feelers`, and `History` treat driven and native runs uniformly.
- Persist each completed turn as an `ExternalAgentRun` carrying its source range (byte offsets or event sequence numbers) so reconnects resume strictly after the last committed turn.
- Keep the runtime's local transcript **read-only**.
- Preserve strict order within each transcript regardless of receipt time or wall-clock drift.
- Keep subagent transcripts in separate child `Conversation` rows linked to their spawning tool call, never leaking subagent turns into the parent stream.
- Remember the three existing reference shapes in the tree:
  - `Claude Code` & `Codex`: hooks reserve empty runs; the transcript owns messages and ledger bindings.
  - `DeepSeek`: hooks carry no turn identity, so the tailer synthesizes runs directly from the session log.

## 4. Supporting native-history `Teleport`

To let users `Teleport` a locally tailed session onto a server `Habitat`, implement two methods on your `AgentTentacle`:

1. **`read_fork_transcript`**: returns the owner's uploaded transcript history up to its latest whole committed turn.
2. **`fork_transcript`**: imports that transcript into the landed thread's empty conversation inside the destination `Habitat` as a resumable runtime session.

The base `AgentTentacle.validate_fork` and `AgentTentacle.fork` handle ownership checks, source thread resolution, project resolution, and creating the landed thread. Validation must never create destinations or runtime sessions (`Awake` calls it before `Teleport` opens the target); the import step must still re-validate the transcript it consumes.

## 5. Companion CLI installer

Add the local hook and stream client under `cli/octomate_cli/tentacles/<runtime>/`:

- Must stay **strictly importable without the `octomate` server package** (depending only on `octomate-protocol` and CLI dependencies).
- Register install/uninstall/status subcommands under the runtime's CLI group.

## 6. Testing native ingest

Exercise both the authenticated WebSocket endpoint and the tailer fold in unit tests:

- Subscribe to `Nerves.events` and verify a parent turn reaches its native thread and settles only **after** its ledger rows are committed and bound.
- Verify silent replay of already-committed turns (zero awake signals).
- Verify restart/resume of unfinished turns after disconnect.
- Verify failed commits emit no settlement signal.
- Verify subagent turns stay out of the parent stream.

See [API Reference: Hooks & Tailer](/en/api/tentacles/hooks/) and [API Reference: Transcript Streaming](/en/api/protocol/stream/).
