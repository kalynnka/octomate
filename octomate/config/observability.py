"""Logging levels and OpenTelemetry/Logfire export settings."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, Field

LogLevel = Annotated[
    Literal["CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG", "NOTSET"],
    BeforeValidator(lambda level: level.upper() if isinstance(level, str) else level),
]


class LoggingConfig(BaseModel):
    """Console log levels: the root level and per-logger overrides."""

    level: LogLevel = "INFO"
    loggers: dict[str, LogLevel] = Field(
        default_factory=dict,
        description="Per-logger level overrides applied on top of `level` — e.g. "
        "`{httpx: WARNING}` to quiet a chatty library.",
    )


class TelemetryInstrumentConfig(BaseModel):
    """Library auto-instrumentation toggles, all off by default: each one traces a
    whole library's internals (every HTTP request, every SQL statement, every model
    round-trip), which is diagnostic-session volume rather than always-on volume.
    Octomate's own spans — the `octomate.*`-scoped ones in `telemetry.py` — are not
    behind these: they always emit whenever tracing itself is on."""

    pydantic_ai: bool = Field(
        default=False,
        description="Trace pydantic-ai internals: model requests, tool calls, and "
        "token usage per agent run.",
    )
    httpx: bool = Field(
        default=False,
        description="Trace every outbound httpx request (LLM providers, Slack, "
        "Lark, NapCat — all of them).",
    )
    sqlalchemy: bool = Field(
        default=False,
        description="Trace every SQL statement the engine executes.",
    )


class LogfireExporterConfig(BaseModel, extra="forbid"):
    """Export traces to Pydantic Logfire when `LOGFIRE_TOKEN` is set in the environment."""

    type: Literal["logfire"] = "logfire"
    base_url: str | None = Field(
        default=None,
        description="Ingest base URL override: a reverse proxy that forwards to "
        "the Logfire region host. Native harness OTLP exporters use the same "
        "destination. None uses the token's region.",
    )


class OtlpExporterConfig(BaseModel, extra="forbid"):
    """Export traces to an OpenTelemetry OTLP/HTTP collector."""

    type: Literal["otlp"] = "otlp"
    endpoint: str = Field(
        min_length=1,
        description="OTLP/HTTP trace endpoint (for example, "
        "http://127.0.0.1:4318/v1/traces). Optional auth headers are read from "
        "`OTEL_EXPORTER_OTLP_HEADERS`.",
    )


type TelemetryExporterConfig = Annotated[
    LogfireExporterConfig | OtlpExporterConfig,
    Field(discriminator="type"),
]


class TelemetryConfig(BaseModel):
    """Telemetry export: service identity, exporter backend, and per-library
    instrumentation."""

    service_name: str = "octomate"
    environment: str = "development"
    distributed_tracing: bool = Field(
        default=True,
        description="Accept incoming trace context so core, habitat, and MCP spans "
        "share a trace. Disable to start new traces at this service boundary.",
    )
    exporter: TelemetryExporterConfig | None = Field(
        default=None,
        description="Trace export destination (`logfire` or `otlp`). None disables remote export.",
    )
    console: bool = False
    scrub: bool = True
    instrument: TelemetryInstrumentConfig = Field(
        default_factory=TelemetryInstrumentConfig,
        description="Per-library auto-instrumentation; see TelemetryInstrumentConfig.",
    )
