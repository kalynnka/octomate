---
title: Observability
description: Configure tentacle-colored logging, Logfire tracing, and unified per-agent OTLP telemetry.
---

Octomate's observability is configured in `config/observability.yaml` across three layers: structured console logging, `Logfire` tracing for core spans, and per-agent native telemetry.

## Logging

```yaml
logging:
  level: INFO
  loggers:
    httpx: WARNING
```

Each tentacle claims its vendor loggers and colors its log lines in the console. On macOS, stream service logs with `octomate service logs --follow` (CLI maintenance logs live in `logs/server.log`). A running server also serves its live FastAPI OpenAPI schema at `/docs`.

## Logfire
```yaml
logfire:
  service_name: octomate
  environment: development
  send_to_logfire: false
  console: false
  scrub: true
  instrument:
    pydantic_ai: false
    httpx: false
    sqlalchemy: false
```

- `send_to_logfire: true` exports spans whenever `LOGFIRE_TOKEN` is set in the process environment.
- `scrub: true` redacts sensitive identifiers (addresses, user/chat/message IDs) while keeping channel and run labels.
- Core spans (kicks, reflex nodes, channel ingest, habitat/workspace operations, and agent runs) emit whenever tracing is enabled. The three `instrument` toggles add high-volume library-level spans for diagnostics.

## Per-agent telemetry

Enable `instrument: true` on an agent tentacle block to attach its native spans under the driving kick's trace:

| Agent | Setting | Behavior |
|---|---|---|
| `Claude Code` | `tentacles.<id>.instrument` | Exports native OTLP spans with parent trace propagation |
| `Codex` | `tentacles.<id>.instrument` | Exports app-server OTLP spans with W3C parent headers injected per request |
| `DeepSeek Harness` | `tentacles.<id>.instrument` | Records session events as log records under the kick span |
| `Inkling` | `logfire.instrument.pydantic_ai` | Uses Pydantic AI instrumentation under the active span |

Your own local native sessions are unaffected — nothing is injected into local CLI processes. For all fields, see [API Reference → Observability](/en/api/config/observability/).
