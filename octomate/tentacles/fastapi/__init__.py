"""The FastAPI REST and live WebSocket channel."""

from octomate.tentacles.fastapi.base import (
    FastapiChromo,
    FastapiDirective,
    FastapiInk,
    FastapiSiphon,
    FastapiTentacle,
)
from octomate.tentacles.fastapi.routers import build_fastapi_router

__all__ = [
    "FastapiChromo",
    "FastapiDirective",
    "FastapiInk",
    "FastapiSiphon",
    "FastapiTentacle",
    "build_fastapi_router",
]
