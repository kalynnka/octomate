"""The application factory: builds the host from the deployment config, configures
Logfire and logging, and registers the tentacles the config declares."""

from __future__ import annotations

import logging
import os
from typing import Literal

import logfire
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanProcessor

from octomate import Octomate
from octomate.config import (
    AcpAgentConfig,
    AcpChannelConfig,
    BareMcpConfig,
    ClaudeCodeConfig,
    CodexConfig,
    DeepseekConfig,
    DesktopConfig,
    DiscoveredOAuthMcpConfig,
    InklingConfig,
    OAuthMcpConfig,
    OctomateConfig,
    TrunklineConfig,
)
from octomate.config.channels import (
    DiscordChannelConfig,
    FastapiChannelConfig,
    LarkChannelConfig,
    NapcatChannelConfig,
    SlackChannelConfig,
)
from octomate.config.observability import (
    LogfireExporterConfig,
    OtlpExporterConfig,
)
from octomate.config.tentacles import TentacleConfigVariant
from octomate.database import engine as db_engine
from octomate.providers import ProviderHttpLogFilter
from octomate.telemetry import parse_otlp_headers
from octomate.tentacles.base import Tentacle, TentacleLogFormatter, TentacleLogHandler
from octomate.tentacles.mcp import build_mcp
from octomate.utils import require_extra_deps

config = OctomateConfig()


def health_probes_are_noise(record: logging.LogRecord) -> bool:
    """Drop access lines for health polls — the console asks every 15s and a
    200 says nothing. Sits on the `uvicorn.access` logger, so console and
    Logfire both skip them; a failing probe still surfaces through the
    console's own offline chip and Logfire's traces."""
    args = record.args
    # uvicorn.access args: (client_addr, method, path, http_version, status).
    return not (
        isinstance(args, tuple) and len(args) == 5 and str(args[2]).endswith("/health")
    )


def keep_mcp_transport_log(record: logging.LogRecord) -> bool:
    """Stateless MCP closes a transport after every HTTP request."""
    return (
        record.levelno != logging.INFO
        or record.getMessage() != "Terminating session: None"
    )


def build_tentacle(
    id: str,
    tentacle_config: TentacleConfigVariant,
    octomate: Octomate,
) -> Tentacle:
    """Instantiate one configured tentacle, importing its implementation lazily so
    disabled integrations never load their SDKs."""
    match tentacle_config:
        case AcpChannelConfig():
            from octomate.tentacles.acp.channel import AcpChannelTentacle

            return AcpChannelTentacle(id=id, octomate=octomate)
        case AcpAgentConfig():
            with require_extra_deps("acp_agent", f"Tentacle {id!r}"):
                from octomate.tentacles.acp.base import AcpAgentTentacle

            return AcpAgentTentacle(
                id=id,
                octomate=octomate,
                config=tentacle_config,
                deps=octomate.managers,
            )
        case InklingConfig():
            with require_extra_deps("inkling", f"Tentacle {id!r}"):
                from tentacles.inkling import build_inkling

                return build_inkling(
                    id, tentacle_config, octomate, deps=octomate.managers
                )
        case ClaudeCodeConfig():
            with require_extra_deps("claude", f"Tentacle {id!r}"):
                from tentacles.claude import ClaudeTentacle

            return ClaudeTentacle(
                octomate, config=tentacle_config, deps=octomate.managers
            )
        case CodexConfig():
            with require_extra_deps("codex", f"Tentacle {id!r}"):
                from tentacles.codex import CodexTentacle

            return CodexTentacle(
                octomate, config=tentacle_config, deps=octomate.managers
            )
        case DeepseekConfig():
            from tentacles.deepseek import DeepseekTentacle

            return DeepseekTentacle(
                octomate, config=tentacle_config, deps=octomate.managers
            )
        case SlackChannelConfig():
            with require_extra_deps("slack", f"Tentacle {id!r}"):
                from tentacles.slack import SlackTentacle

            return SlackTentacle(
                id, octomate, config=tentacle_config, managers=octomate.managers
            )
        case LarkChannelConfig():
            with require_extra_deps("lark", f"Tentacle {id!r}"):
                from tentacles.lark import LarkTentacle

            return LarkTentacle(
                id, octomate, config=tentacle_config, managers=octomate.managers
            )
        case DiscordChannelConfig():
            with require_extra_deps("discord", f"Tentacle {id!r}"):
                from tentacles.discord import DiscordTentacle

            return DiscordTentacle(
                id, octomate, config=tentacle_config, managers=octomate.managers
            )
        case NapcatChannelConfig():
            from tentacles.napcat import NapcatTentacle

            return NapcatTentacle(
                id, octomate, config=tentacle_config, managers=octomate.managers
            )
        case FastapiChannelConfig():
            from octomate.tentacles.fastapi import FastapiTentacle

            return FastapiTentacle(
                id, octomate, config=tentacle_config, managers=octomate.managers
            )
        case TrunklineConfig():
            from octomate.tentacles.trunkline import TrunklineTentacle

            return TrunklineTentacle(id, octomate, config=tentacle_config)
        case DesktopConfig():
            from octomate.tentacles.desktop import DesktopTentacle

            return DesktopTentacle(id, octomate, config=tentacle_config)
        case BareMcpConfig() | OAuthMcpConfig() | DiscoveredOAuthMcpConfig():
            return build_mcp(id, tentacle_config, octomate)


def create_app() -> Octomate:
    """Build the Octomate FastAPI app.

    All setup lives here, not at import time, so that uvicorn's reload supervisor
    and worker processes can import this module without re-running logfire
    instrumentation, channel auth, and the rest. Only the process that actually
    serves calls the factory (`octomate service serve --reload`). The Octomate
    server runner enters tentacles after Uvicorn opens its HTTP listener.
    """
    telemetry = config.telemetry
    additional_processors: list[SpanProcessor] = []
    send_to_logfire: Literal["if-token-present", False] = False
    advanced: logfire.AdvancedOptions | None = None
    match telemetry.exporter:
        case LogfireExporterConfig(base_url=base_url):
            send_to_logfire = "if-token-present"
            advanced = logfire.AdvancedOptions(base_url=base_url) if base_url else None
        case OtlpExporterConfig(endpoint=raw_endpoint):
            endpoint = raw_endpoint.rstrip("/")
            if not endpoint.endswith("/v1/traces"):
                endpoint += "/v1/traces"
            os.environ["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] = endpoint
            additional_processors.append(
                BatchSpanProcessor(
                    OTLPSpanExporter(
                        endpoint=endpoint,
                        headers=parse_otlp_headers(
                            os.environ.get("OTEL_EXPORTER_OTLP_HEADERS")
                        )
                        or None,
                    )
                )
            )
        case None:
            pass
    logfire.configure(
        service_name=telemetry.service_name,
        environment=telemetry.environment,
        distributed_tracing=telemetry.distributed_tracing,
        send_to_logfire=send_to_logfire,
        additional_span_processors=additional_processors or None,
        advanced=advanced,
        console=logfire.ConsoleOptions() if telemetry.console else False,
        scrubbing=logfire.ScrubbingOptions(
            extra_patterns=[
                "conversation_address",
                "source_address",
                "target_address",
                "user_id",
                "chat_id",
                "responder_id",
                "message_id",
            ]
        )
        if telemetry.scrub
        else False,
    )
    # Library auto-instrumentation is opt-in per library (diagnostic-session volume);
    # Octomate's own octomate.*-scoped spans are not behind these flags.
    if telemetry.instrument.pydantic_ai:
        logfire.instrument_pydantic_ai()
    if telemetry.instrument.httpx:
        logfire.instrument_httpx()
    if telemetry.instrument.sqlalchemy:
        logfire.instrument_sqlalchemy(engine=db_engine())

    octomate = Octomate(
        config=config,
        oauth_encryption_key=config.oauth.encryption_key,
    )

    console_handler = TentacleLogHandler(
        show_time=False,
        show_level=False,
        show_path=False,
        rich_tracebacks=True,
        tracebacks_show_locals=False,
        tracebacks_extra_lines=1,
        tracebacks_max_frames=12,
    )
    # Tint the level + each tentacle's header, but only on a real terminal so the
    # ANSI codes don't leak into piped/redirected logs.
    console_handler.setFormatter(
        TentacleLogFormatter(octomate, colorize=console_handler.console.is_terminal)
    )
    logging.basicConfig(
        level=config.logging.level,
        handlers=[console_handler, logfire.LogfireLoggingHandler()],
        force=True,
    )
    # Uvicorn wired its own handlers before importing this factory, which is why
    # its lines arrive bare ("INFO: ...") and never reach Logfire. Route its
    # loggers through the root pipeline instead: one format, one Logfire sink.
    for uvicorn_logger_name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(uvicorn_logger_name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
    logging.getLogger("uvicorn.access").addFilter(health_probes_are_noise)
    logging.getLogger("mcp.server.streamable_http").addFilter(keep_mcp_transport_log)
    # The inkling agent's cache-bust monitor reports through `warnings`, which otherwise
    # writes straight to stderr and never reaches Logfire — where a cache collapse is
    # only visible as a cost and latency regression nobody attributes to a busted prefix.
    logging.captureWarnings(True)
    # Both HTTP clients log every request at INFO; keep the LLM-provider round-trips and drop
    # the rest (Lark cardkit streaming PUTs especially). Logfire still traces every
    # request regardless. Per-logger overrides from config win.
    for name in ("httpx2", "httpx"):
        http_logger = logging.getLogger(name)
        http_logger.setLevel(logging.INFO)
        http_logger.addFilter(ProviderHttpLogFilter(octomate.providers))
    # watchfiles logs a line per change detected, and the Claude transcript tailer keeps
    # a watch on a directory its client rewrites through every turn — a stream of "1
    # change detected" saying only that a file moved. What came of the change is the
    # session's own story, which the hook and tailer lines tell.
    logging.getLogger("watchfiles").setLevel(logging.WARNING)
    for name, level in config.logging.loggers.items():
        logging.getLogger(name).setLevel(level)

    for id, tentacle_config in config.tentacles.items():
        if not tentacle_config.enabled:
            continue
        octomate.connect(build_tentacle(id, tentacle_config, octomate))

    return octomate
