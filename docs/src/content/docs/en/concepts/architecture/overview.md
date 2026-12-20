---
title: System Overview
description: High-level architecture of Octomate's core coordinator, one-way nerves, Reflex graph, Tentacles, Habitats, and native Tailers.
---

Octomate acts as an **agent relay and workspace coordinator**. On one side sit the harnesses you already use (`Claude Code`, `Codex`, `DeepSeek Harness`, `ACP`, and in-process `Inkling`); on the other sit `Trunkline` and your chat channels (`Slack`, `Lark / Feishu`, `Discord`, `NapCat`). In the middle sit one durable conversation ledger, one `Reflex` state machine, one `MCP Proxy`, and isolated `Habitat` workspaces.

## Component topology

```mermaid
flowchart TD
    Chat["Channels (Slack · Lark · Discord · NapCat)"] --> ChannelT["ChannelTentacle (Chromo · Ink · Siphon · Feelers)"]
    Web["Trunkline & External Clients"] --> ClientAPI["HTTP + WebSocket Client API"]
    Local["Local Native Agents (Claude · Codex · DSH)"] --> Hooks["Hook Routers + Transcript Tailers"]

    ChannelT --> Signals["Nerves.signals (Inbound)"]
    ClientAPI --> Signals
    Hooks --> Tailer["Native Tailer"]

    Signals --> AgentT["AgentTentacle (Sensing · Reflex Graph)"]
    Tailer --> AgentT

    AgentT --> Managers["Core Managers (Arcanus + SQLite WAL)"]
    AgentT --> Habitat["Habitat (native · SRT · SBX) + Volumes + REH"]
    AgentT --> MCP["Octomate MCP & MCP Proxy"]

    AgentT --> Events["Nerves.events (Outbound)"]
    Tailer --> Events

    Events --> ChannelT
    Events --> ClientAPI
```

## Core pieces

- **`Octomate` (`octomate/base.py`)** — the coordinator owning all `Manager`s and connected `Tentacle`s. Startup reconciles projects, probes the workspace fork mechanism, mounts `MCP` transport, enters agents and connectors concurrently first (so model catalogs are ready), then enters channels (30-second budget per tentacle). Shutdown exits channels first so nothing ingests into closing sessions.
- **Managers (`octomate/managers/`)** — the sole persistence layer using `Arcanus` transmuters over SQLite WAL (`PRAGMA foreign_keys=ON`).
- **Two one-way `Nerve`s (`octomate/nerve.py`)** — `Nerves.signals` sends work inbound to owning agents; `Nerves.events` broadcasts outbound `Impulse` streams to subscribing channels and consoles. Nothing is answered over a nerve, and late readers hydrate from the ledger first.
- **`Reflex` (`octomate/reflex/`)** — a typed `pydantic-graph` state machine executed by the owning `AgentTentacle` for every turn, command, approval resumption, and `Gateway` handoff.
- **`Habitat` & `Volume` (`octomate/habitat/`)** — isolates agent execution (`native`, `SRT`, `SBX`) and separates sensitive `profiles/` from `shared/home/` while exposing `REH` for human IDE attachment.
- **`Siphon` & `Feelers` (`octomate/tentacles/siphon.py`, `feelers/`)** — per-thread ordered outbound rendering translating core events into each channel's native UI.

Continue with [Module Boundaries](/en/concepts/architecture/boundaries/), [Nerve & Reflex](/en/concepts/architecture/nerve-and-reflex/), and [Habitats & Volumes](/en/concepts/architecture/habitats-and-volumes/).
