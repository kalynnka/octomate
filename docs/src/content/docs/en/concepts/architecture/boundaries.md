---
title: Module Boundaries
description: One-way dependency rules, lazy vendor SDK loading, current repository layout, and the planned modular package split.
---

Octomate enforces strict **one-way dependencies** between protocol contracts, core domain logic, concrete tentacle implementations, and application transports.

## Dependency direction

```mermaid
flowchart BT
    Protocol["octomate_protocol (Wire Contracts)"]
    Core["octomate (Core · Managers · Nerve · Reflex · Base Contracts)"]
    Tentacles["Concrete Tentacles (Agents · Channels · MCP)"]
    App["App Assembly & Transports (REST · WebSocket · Future Local RPC)"]
    Web["Trunkline Web UI"]
    CLI["octomate_cli"]

    Core --> Protocol
    Tentacles --> Core
    App --> Core
    App --> Tentacles
    CLI --> Protocol
    Web -.->|HTTP + WS| App
    CLI -.->|HTTP + WS| App
```

- **Tentacles depend on Core directly.** Concrete implementations import `AgentTentacle`, `ChannelTentacle`, managers, and Pydantic schemas straight from `octomate` — no parallel SDK or duplicate shadow schemas.
- **Core never imports concrete tentacles.** Core managers, `Reflex`, and auth operate purely on base contracts and declared capabilities (`surfaces`, `thread_strategy`, `supports_session_fork`), never `isinstance(..., ConcreteTentacle)`.
- **Tentacles never import each other.** Each vendor integration is isolated and imported lazily inside builders/factories so disabled tentacles cost **zero startup memory** (avoiding eager imports of heavy vendor SDKs such as `lark_oapi`, `claude_agent_sdk`, or `openai_codex` can save >160 MiB at startup).

## Current layout vs planned modularization

| Area | Today (shipped) | Planned evolution |
|---|---|---|
| Core & concrete tentacles | Co-located under `octomate/` (`octomate/tentacles/<vendor>/`), lazily imported in builders | Sibling import packages (`octomate`, `octomate_tentacles`, `octomate_app`) shipped together in one wheel |
| `Octomate` host | Subclasses `FastAPI` in `octomate/base.py` | Pure domain coordinator constructed by `octomate_app`, mounted into REST/WebSocket (and optional local RPC) transports |
| `Trunkline` backend | Mounted under `/api/trunkline/...` inside `octomate/tentacles/trunkline/` | Generalized public Client API shared by `Trunkline` web, planned `Electron` desktop shell, CLI, and third-party clients |
| Shared packages | `protocol/` (`octomate_protocol`) and `cli/` (`octomate_cli`) already live in a `uv` workspace | Unchanged — keeps CLI lightweight and independent of server runtime deps |

When adding new code today, keep every new module compliant with the target one-way arrows above so future package extraction stays purely mechanical. See [Tentacle Principles](/en/concepts/protocols/principles/).
