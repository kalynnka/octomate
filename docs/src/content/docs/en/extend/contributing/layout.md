---
title: Repository Layout
description: High-level map of the Octomate monorepo — core server, tentacles, habitats, protocol, CLI, Trunkline workbench, Astro Starlight docs, and tests.
---

Octomate is a single monorepo containing three Python distributions (`octomate`, `octomate-cli`, `octomate-protocol`), the `Trunkline` React frontend, and the Astro Starlight documentation site.

```text
octomate/
├── octomate/                Core server package (Python)
│   ├── base.py              Octomate coordinator & FastAPI application
│   ├── app.py               Application factory: config in, tentacles connected
│   ├── nerve.py             Outbound event nerve & inbound signal nerve
│   ├── events.py            Typed outbound event vocabulary
│   ├── signals.py           Typed inbound control & wake signals
│   ├── reflex/              Reflex graph: nodes, state, deferred suspender
│   ├── tentacles/           Base contracts (agent, channel, mcp, feelers, hooks,
│   │                        tailer, acp) + concrete platform/runtime packages
│   ├── habitat/             Execution environments (native, SRT, SBX) & REH bridge
│   ├── capabilities/        Agent toolsets: gateway, ask, todos, history, mcp
│   ├── managers/            Domain managers owning Arcanus persistence & locks
│   ├── schemas/             Arcanus transmuters & Pydantic domain schemas
│   ├── types/               Shared lightweight types (permissions, JSON, enums)
│   ├── models/              SQLAlchemy ORM table definitions
│   ├── config/              Pydantic settings models & packaged YAML defaults
│   ├── mcp/                 Served Octomate MCP server & upstream MCP proxy
│   ├── oauth/               Authorization Code + Device flows & token store
│   └── migrations/          Alembic schema migrations
├── protocol/                octomate-protocol: wire contracts shared by server & CLI
├── cli/octomate_cli/        octomate-cli: operator CLI & local hook/stream clients
├── trunkline/               React 19 + Vite workbench & Lonetrail design system
├── docs/                    Bilingual Astro Starlight docs site (EN + ZH)
│   ├── astro.config.mjs     Starlight 5-tab sidebar, locales, Trunkline style bridge
│   ├── scripts/             Static Griffe API reference generator (generate_api.py)
│   └── src/                 Lonetrail overrides, components & content/docs/{en,zh}/
└── tests/                   Unit, integration, support fakes & opt-in trigger suites
```

See [Module Boundaries](/en/concepts/architecture/boundaries/) for the dependency rules between these directories and the roadmap for splitting concrete tentacles from core.
