"""Desktop-only host tentacle holding local configuration routes."""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, ClassVar, Literal

import yaml
from fastapi import APIRouter, HTTPException, Security
from octomate_protocol.config import config_home, data_root
from pydantic import BaseModel, Field, HttpUrl, SecretStr
from rich.style import Style

from octomate.auth import current_user
from octomate.config.desktop import DesktopConfig
from octomate.config.observability import (
    LogfireExporterConfig,
    OtlpExporterConfig,
    TelemetryConfig,
    TelemetryExporterConfig,
    TelemetryInstrumentConfig,
)
from octomate.schemas.user import User
from octomate.tentacles.base import Tentacle

TelemetryMode = Literal["off", "logfire", "otlp"]


class TelemetryInstrumentView(BaseModel):
    """Per-library auto-instrumentation switches."""

    pydantic_ai: bool = False
    httpx: bool = False
    sqlalchemy: bool = False


class TelemetrySettingsView(BaseModel):
    """Current local Desktop telemetry settings without exposing raw secrets."""

    mode: TelemetryMode
    service_name: str
    environment: str
    base_url: str | None = None
    otlp_endpoint: str | None = None
    has_logfire_token: bool = False
    has_otlp_headers: bool = False
    instrument: TelemetryInstrumentView = Field(default_factory=TelemetryInstrumentView)
    restart_required: bool = False


class TelemetrySettingsUpdate(BaseModel):
    """Update payload for local Desktop Logfire or OpenTelemetry configuration."""

    mode: TelemetryMode
    service_name: str = Field(default="octomate", min_length=1, max_length=100)
    environment: str = Field(default="development", min_length=1, max_length=100)
    base_url: HttpUrl | None = None
    otlp_endpoint: HttpUrl | None = None
    logfire_token: SecretStr | None = None
    clear_logfire_token: bool = False
    otlp_headers: SecretStr | None = None
    clear_otlp_headers: bool = False
    instrument: TelemetryInstrumentView = Field(default_factory=TelemetryInstrumentView)


def read_dotenv_values(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    return values


def update_dotenv_keys(path: Path, updates: dict[str, str | None]) -> None:
    """Atomically update selected keys in `.env` while keeping `0o600` permissions."""
    existing_lines = (
        path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    )
    remaining = dict(updates)
    output: list[str] = []
    for raw in existing_lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            output.append(raw)
            continue
        key, _, _ = stripped.partition("=")
        key = key.strip()
        if key not in remaining:
            output.append(raw)
            continue
        value = remaining.pop(key)
        if value is not None:
            output.append(f"{key}={value}")
    for key, value in remaining.items():
        if value is not None:
            output.append(f"{key}={value}")
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as pending:
        pending.write("\n".join(output) + ("\n" if output else ""))
        pending_path = Path(pending.name)
    os.chmod(pending_path, 0o600)
    pending_path.replace(path)


def write_observability_config(home: Path, updated_telemetry: TelemetryConfig) -> None:
    """Atomically write `telemetry:` into `observability.yaml`."""
    obs_path = home / "observability.yaml"
    existing_obs = (
        yaml.safe_load(obs_path.read_text(encoding="utf-8"))
        if obs_path.is_file()
        else {}
    )
    if not isinstance(existing_obs, dict):
        existing_obs = {}
    existing_obs.pop("logfire", None)
    existing_obs["telemetry"] = updated_telemetry.model_dump(mode="json")
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=home, delete=False
    ) as pending:
        yaml.safe_dump(existing_obs, pending, sort_keys=False)
        pending_path = Path(pending.name)
    pending_path.replace(obs_path)


@dataclass
class DesktopTentacle(Tentacle):
    """Tentacle exposing local-only Octomate Desktop configuration and management APIs.

    Never connected in server deployments, so Desktop-only endpoints do not exist
    outside local Desktop instances.
    """

    type: ClassVar[str] = "desktop"
    brand_color: ClassVar[Style | None] = Style(color="#D4621A", bold=True)

    config: DesktopConfig = field(kw_only=True)

    @property
    def log_names(self) -> tuple[str, ...]:
        return (type(self).__module__,)

    def desktop_paths(self) -> tuple[Path, Path]:
        """Verify and return `(data_root, config_home)` for a local Desktop instance."""
        root = data_root()
        home = config_home()
        if (
            self.octomate.config.auth is None
            or not self.octomate.config.auth.local.enabled
            or home != root / "config"
            or not home.is_dir()
        ):
            raise HTTPException(
                404, "Desktop settings are only available in Octomate Desktop."
            )
        return root, home

    def telemetry_view(
        self, root: Path, *, restart_required: bool = False
    ) -> TelemetrySettingsView:
        cfg = self.octomate.config.telemetry
        dotenv = read_dotenv_values(root / ".env")
        has_logfire_token = bool(
            dotenv.get("LOGFIRE_TOKEN") or os.environ.get("LOGFIRE_TOKEN")
        )
        has_otlp_headers = bool(
            dotenv.get("OTEL_EXPORTER_OTLP_HEADERS")
            or os.environ.get("OTEL_EXPORTER_OTLP_HEADERS")
        )
        mode: TelemetryMode
        base_url: str | None = None
        otlp_endpoint: str | None = None
        match cfg.exporter:
            case LogfireExporterConfig(base_url=configured_base_url):
                mode = "logfire"
                base_url = configured_base_url
            case OtlpExporterConfig(endpoint=configured_endpoint):
                mode = "otlp"
                otlp_endpoint = configured_endpoint
            case None:
                mode = "off"
        return TelemetrySettingsView(
            mode=mode,
            service_name=cfg.service_name,
            environment=cfg.environment,
            base_url=base_url,
            otlp_endpoint=otlp_endpoint,
            has_logfire_token=has_logfire_token,
            has_otlp_headers=has_otlp_headers,
            instrument=TelemetryInstrumentView(
                pydantic_ai=cfg.instrument.pydantic_ai,
                httpx=cfg.instrument.httpx,
                sqlalchemy=cfg.instrument.sqlalchemy,
            ),
            restart_required=restart_required,
        )

    def routers(self) -> tuple[APIRouter]:
        router = APIRouter(prefix="/api/desktop", tags=[self.type])

        @router.get("/telemetry")
        async def get_telemetry(
            _user: Annotated[User, Security(current_user, scopes=["api:read"])],
        ) -> TelemetrySettingsView:
            """Read local Desktop Logfire / OpenTelemetry export settings."""
            root, _ = self.desktop_paths()
            return self.telemetry_view(root)

        @router.put("/telemetry")
        async def update_telemetry(
            body: TelemetrySettingsUpdate,
            _user: Annotated[User, Security(current_user, scopes=["api:write"])],
        ) -> TelemetrySettingsView:
            """Persist local Desktop Logfire / OpenTelemetry settings to config and `.env`."""
            root, home = self.desktop_paths()
            dotenv_path = root / ".env"
            dotenv_values = read_dotenv_values(dotenv_path)

            if body.mode == "otlp" and body.otlp_endpoint is None:
                raise HTTPException(
                    422,
                    "An OpenTelemetry OTLP endpoint URL is required for OTLP mode.",
                )
            has_existing_token = bool(
                dotenv_values.get("LOGFIRE_TOKEN") or os.environ.get("LOGFIRE_TOKEN")
            )
            incoming_token = (
                body.logfire_token.get_secret_value().strip()
                if body.logfire_token is not None
                else ""
            )
            if (
                body.mode == "logfire"
                and not incoming_token
                and (body.clear_logfire_token or not has_existing_token)
            ):
                raise HTTPException(
                    422, "A Logfire write token is required for Logfire mode."
                )

            env_updates: dict[str, str | None] = {}
            if body.clear_logfire_token:
                env_updates["LOGFIRE_TOKEN"] = None
                os.environ.pop("LOGFIRE_TOKEN", None)
            elif incoming_token:
                if "\n" in incoming_token or "\r" in incoming_token:
                    raise HTTPException(422, "Logfire token must be a single line.")
                env_updates["LOGFIRE_TOKEN"] = incoming_token
                os.environ["LOGFIRE_TOKEN"] = incoming_token

            incoming_headers = (
                body.otlp_headers.get_secret_value().strip()
                if body.otlp_headers is not None
                else ""
            )
            if body.clear_otlp_headers:
                env_updates["OTEL_EXPORTER_OTLP_HEADERS"] = None
                os.environ.pop("OTEL_EXPORTER_OTLP_HEADERS", None)
            elif incoming_headers:
                if "\n" in incoming_headers or "\r" in incoming_headers:
                    raise HTTPException(422, "OTLP headers must be a single line.")
                env_updates["OTEL_EXPORTER_OTLP_HEADERS"] = incoming_headers
                os.environ["OTEL_EXPORTER_OTLP_HEADERS"] = incoming_headers

            if env_updates:
                await asyncio.to_thread(update_dotenv_keys, dotenv_path, env_updates)

            exporter: TelemetryExporterConfig | None = None
            match body.mode:
                case "logfire":
                    base_url = (
                        str(body.base_url).rstrip("/")
                        if body.base_url is not None
                        else None
                    )
                    exporter = LogfireExporterConfig(base_url=base_url)
                case "otlp":
                    if body.otlp_endpoint is None:
                        raise HTTPException(
                            422,
                            "An OpenTelemetry OTLP endpoint URL is required for OTLP mode.",
                        )
                    exporter = OtlpExporterConfig(
                        endpoint=str(body.otlp_endpoint).rstrip("/")
                    )
                case "off":
                    exporter = None

            updated_telemetry = TelemetryConfig(
                service_name=body.service_name.strip(),
                environment=body.environment.strip(),
                exporter=exporter,
                distributed_tracing=self.octomate.config.telemetry.distributed_tracing,
                console=self.octomate.config.telemetry.console,
                scrub=self.octomate.config.telemetry.scrub,
                instrument=TelemetryInstrumentConfig(
                    pydantic_ai=body.instrument.pydantic_ai,
                    httpx=body.instrument.httpx,
                    sqlalchemy=body.instrument.sqlalchemy,
                ),
            )

            await asyncio.to_thread(write_observability_config, home, updated_telemetry)

            self.octomate.config.telemetry = updated_telemetry
            return self.telemetry_view(root, restart_required=True)

        return (router,)
