---
title: Persistence
description: Arcanus transmuter persistence over SQLAlchemy and SQLite WAL, core domain tables, ThreadCursor, command receipts, stored file copies, CJK-aware FTS5 search, spills, and Alembic discipline.
---

Octomate persists structured state in SQLite (with Postgres compatibility guardrails for future multi-node deployments) through [Arcanus](https://kalynnka.github.io/arcanus/), uniting Pydantic validation and SQLAlchemy ORM mapping into one typed transmuter object.

## Two-layer separation

- **ORM Models (`octomate/models/`)** — SQLAlchemy declarative tables owning columns, indexes, foreign-key constraints, and column documentation (`comment=`).
- **Schemas (`octomate/schemas/`)** — Arcanus transmuters mapped onto those models. Managers and all application code work exclusively with schemas — mutating loaded transmuter fields and committing rather than issuing ad-hoc SQL updates or importing ORM models directly.

Every SQLite connection enables four pragmas (`octomate/database.py`): `journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`, and `foreign_keys=ON` (enforced identically in tests).

## Domain tables in `octomate/models/`

```text
Thread (threads)                          continuous DM, group room, or focused task thread
 ├─ parent_thread_id                      optional one-level parent group room
 ├─ project_id + thread_additional_projects  primary & additional owned Projects
 ├─ ThreadCursor (thread_cursors)         separate agent read position vs owner target
 ├─ ThreadLedger (thread_ledgers)         inherited & own ledger views up to fork cuts
 ├─ ThreadMessage (thread_messages)       visible chat ledger (+ thread_messages_fts)
 │   ├─ ThreadCommand                     idempotent explicit command receipt + outcome
 │   ├─ ThreadArtifact                    reference to an owned Artifact
 │   └─ MessageBinding ──▶ ModelMessage
 ├─ Handoff (channel_handoffs)            append-only agent ownership transfers
 ├─ Kick (kicks)                          recorded reflex run timings & outcomes
 └─ Conversation (conversations)          one per (agent, subagent) in the thread
      ├─ AgentRun (agent_runs, conversation_runs)      polymorphic driven/native turns
      ├─ Compaction (compactions, compaction_memberships, conversation_compactions)
      ├─ ModelMessage (model_messages)    model transcript messages
      └─ Todo (todos)                     Inkling per-conversation checklists

Projects & Storage
 ├─ Project (projects) ──▶ Volume (volumes)  user-owned persistent Project / tree / slot / profile volumes
 └─ File (files)                             owned uploaded files & persisted media thumbnails

Assets, Integrations & Execution
 ├─ Artifact (artifacts)                  FileArtifact | HtmlArtifact | McpAppArtifact
 ├─ SkillPack / Skill / SkillFile         user-owned Agent Skill snapshots
 ├─ Mcp / McpCatalog                      per-user MCP installs & persisted tool catalogs
 ├─ DeferredActionBatch / DeferredAction  pending & resolved approvals / questions
 ├─ StepEvent / Snapshot / ToolEffect     Inkling harness step state & tool-output spills
 └─ Users, Auth & OAuth                   users, user_profiles, user_invitations, user_sessions,
                                          profile_binding_sessions, api_keys (user & runtime),
                                          oauth_clients/grants/authorizations/tokens,
                                          oauth_operations, oauth_connections
```

Runs are polymorphic on `kind`, so a native turn replayed from a transcript carries its byte range, last line, and runtime turn ID alongside a driven run's fields.

## Rooms, threads, cursors, and receipts

- **Rooms vs task threads:** A chat room and a focused task thread share the `Thread` model. A room message opens a sub-thread seeded with a recent room recap; active agent ownership is recorded via append-only `Handoff` rows, while group room roots remain unowned so one exchange never hijacks future room messages.
- **Visible ledger vs private model context:** `ThreadMessage` holds visible human/agent messages; `Conversation` holds each agent's separate model transcript (`ModelMessage`). History search and handoff briefs operate on the ledger rather than copying another agent's private transcript. Message handles (`#msg:<platform_id>`) let tools cite or page around exact messages.
- **Separate reading cursor (`ThreadCursor`):** `thread_cursors` tracks two independent message pointers per thread — `position` (last message accepted by the running agent) and `target` (last message the owner asked the agent to read, inclusive). This decouples mid-turn follow-ups (`Steer` / `NudgeSignal`) from turn execution without losing unread messages.
- **Idempotent command receipts (`ThreadCommand`):** A typed variant of a ledger message keyed by `delivery_id`, recording the target conversation, raw command invocation, and optional terminal outcome. The command manager commits the receipt *before* runtime dispatch and records its outcome afterward; retrying the same `delivery_id` returns the saved receipt without re-invoking the runtime. Command rows stay visible in history but are excluded from pending chat prompts without advancing `ThreadCursor`.

## Stored file copies & thumbnails

File metadata and reusable thumbnails (for images, videos, and PDFs) live in SQLite (`files`) while raw bytes live in the OpenDAL storage backend:

- `FileManager.copy` copies a complete stored file under a fresh ID and storage key, checking that no destination object already exists.
- `FileManager.partial_copy` snapshots an exact byte prefix ending at an exclusive byte offset while holding the source file lock — used by native `Codex` forks so a Teleported thread retains only the completed transcript prefix independent of later local appends.
- Callers commit returned metadata in their own transaction; a failed transaction cleans up the copied bytes automatically.

## CJK-aware FTS5 search & tool spills

- **History search (`thread_messages_fts`):** Only visible `ThreadMessage.message_text` is indexed in a derived SQLite FTS5 virtual table combining Porter stemming with CJK character segmentation (`separate_zh_chars`), maintained by insert/update/delete triggers inside the ledger's own transaction. Because the index is derived, rebuilding it loses no history. Trigger SQL is maintained in Alembic migrations because autogenerate ignores virtual tables.
- **Tool-output spills:** Oversized tool returns are compressed and stored whole in SQLite under a handle minted by the tool-output capability, then pruned after their retention window. Storing spills in the database rather than host temp files keeps resume semantics independent of which process handles the next turn.

## Alembic migration discipline

- **Never hand-write schema operations.** Generate every migration with `uv run alembic revision --autogenerate -m "..."` against a **copy** of a database (`OCTOMATE_DB_URL` explicitly pointed at the copy), then adjust docstrings, data backfills, or unwanted inferred operations.
- **Single source of truth for comments:** column `comment=` strings on ORM models flow automatically into migrations.
- **Batch mode & SQLite/Postgres parity:** `alembic/env.py` resolves `OCTOMATE_DB_URL` identically to the server, runs SQLite migrations in batch mode (`ALTER` compatibility), excludes FTS5 virtual tables from autogenerate diffs, and isolates SQLite pragmas strictly to the SQLite engine connect hook so migrating to `postgresql+asyncpg://` remains clean.

See [API Reference → Managers](/en/api/managers/) and [API Reference → Schemas & Types](/en/api/schemas/).
