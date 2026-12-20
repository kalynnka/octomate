---
title: Agent Commands & Skills
description: Implementing probe_commands, frozen CommandDescriptor subclasses, execute_command, turn-guard validation, and idempotent delivery receipts.
---

Octomate separates **command discovery** (`probe_commands`) from **guarded command execution** (`execute_command`) so channels and UIs can expose a runtime's slash commands and skills without guessing slash syntax or fabricating prompts.

## 1. Discovery (`probe_commands` & `CommandCatalog`)

`AgentTentacle` exposes `discover_commands(context, *, refresh=False, prefix="")`, backed by `CommandManager` (`octomate.commands`). Runtime adapters override `probe_commands(context) -> CommandCatalog`:

- **Read-only guarantee:** discovery must never send a model prompt, create a thread, open a workspace directory, or create a session. If the runtime requires a live session first, return `status="unavailable"` with a clear `message`.
- **Statuses:** `"ready"`, `"loading"`, `"unsupported"`, `"unavailable"`, or `"failed"`. Only `"ready"` catalogs may contain descriptors; an empty discovery returns `"ready"` with `descriptors=set()`. Non-ready statuses require a `message`.
- **Caching:** `CommandManager` maintains an LRU cache of up to 256 catalogs keyed by `CommandCatalogKey(user_id, agent_id, conversation_id)` with a 10-second per-probe timeout. Concurrent lookups for the same key share one probe; context changes supersede and cancel prior probes.
- **Invalidation:** call `self.commands.invalidate(agent_id=self.id, conversation_id=...)` on reconnect, permission changes, or runtime catalog-change events.

```python
return CommandCatalog(
    context=context,
    descriptors=descriptors,
    status="ready",
)
```

### Standard `CommandDescriptor` fields

Channels read **only** these fields:

| Field | Channel contract |
|---|---|
| `id` | Opaque selection ID submitted back to the owning tentacle (unique within the catalog; names may repeat). |
| `name` | Upstream command or skill name used for display and case-insensitive `prefix` filtering. |
| `description` | Upstream human-readable description. |
| `argument_hint` | Free-form hint text; never parsed as a typed schema. |
| `accepts_attachments` | Offer attachments only when `True` (`False` = unsupported, `None` = unspecified). |
| `requires_conversation` | Defaults to `True`; opt out only for direct read-only inspections valid before a conversation exists. |
| `unavailable_reason` | Displays a known command disabled with its explanation; refused before dispatch or receipt creation. |
| `unavailable_kind` | Distinguishes a missing context prerequisite from an unimplemented runtime command. |

### Extending `CommandDescriptor`

Subclass `CommandDescriptor` with `frozen=True` in your tentacle's schema module to retain runtime-specific invocation metadata (using hashable types — `tuple`, `frozenset`, frozen models):

```python
class CodexCommandDescriptor(CommandDescriptor, frozen=True):
    path: Path = Field(description="The upstream skill path used for invocation.")
```

`CommandCatalog.descriptors` is a `set` serialized via Pydantic's `SerializeAsAny` so subclass fields survive serialization while channels still validate against base `CommandDescriptor`. Tentacles rehydrating serialized metadata validate with their own subclass.

## 2. Auditing command ownership

Before enabling any special runtime command, inspect the actual headless SDK surface (do not assume terminal, desktop, and SDK commands match) and classify each command:

| Category | Required behavior |
|---|---|
| Native inspection or state change | Call the native control API directly and yield a `CommandResult` without creating a model run. An async queue ack is not proof of completion. |
| Agent activity | Yield normal agent `StreamEvents` ending with `AgentRunResultEvent` through the `Reflex` command entry, preserving approvals and gateway capabilities. |
| Octomate-owned state | Route model, effort, permission, project, thread, and conversation changes through their Octomate owners so the next turn does not overwrite them. |
| Channel-owned control | Keep the descriptor neutral (identity + availability) so each channel decides whether to render its own picker. Match built-in definition IDs, never display names. |
| Unsupported feature | Keep visible with a specific `unavailable_reason` rather than silently failing or falling back to a plain prompt. |

:::caution[Never fall back to plain prompts]
Never forward an unrecognized slash string as a normal chat prompt. Goal/autonomous-loop commands also remain excluded by `CommandManager` until continuation has an owned lifecycle.
:::

## 3. Execution (`execute_command`), turn guard & receipts

`execute_command` is a lazy async generator receiving explicit `CommandIntent` and raw arguments:

- A direct command yields a single `CommandResult` (with message segments) or `CommandError`.
- A command that triggers agent work yields standard `StreamEvents` ending with `AgentRunResultEvent`. If a command emits both control feedback and an agent turn (like `DeepSeek`'s `/plan <message>`), emit direct feedback as `MessageSentEvent` followed by the run stream.
- Closing the generator must release all SDK resources, even if the consumer stops early.

### Two-step guarded dispatch

Callers dispatch explicit commands over `Nerves.signals` via `CommandSignal(context, intent, delivery_id)` or through the HTTP endpoint `POST /api/commands/execute`:

1. **`commands.validate(agent, context, invocation, delivery_id=...)`**:
   - Verifies user authentication, channel enablement, linked profile (for IM or existing conversations), agent ownership, and rejects subagent conversations.
   - Refreshes the catalog, verifies membership and attachment support, and acquires the **turn guard** (busy conversations fail immediately — never queued).
   - Yields either an immediate refusal/replay outcome or `ValidatedCommand(surface, profile, descriptor)`.
2. **`commands.execute(agent, context, invocation, validated, delivery_id=...)`** (entered *inside* the validation context so the same turn guard spans both):
   - Commits an idempotent **command receipt** keyed by `delivery_id` on the addressed chat surface before runtime dispatch (for existing conversations).
   - Retrying the same `delivery_id` returns the saved `CommandOutcome` (re-presenting saved direct feedback without replaying agent activity). A receipt belonging to a different sender/conversation/invocation or lacking a finished outcome is refused to prevent duplicate side effects.
   - Always invalidates that conversation's cached catalog after cleanup, even on error.

See [API Reference: Commands Schema](/en/api/schemas/commands/) and [API Reference: CommandManager](/en/api/managers/commands/).
