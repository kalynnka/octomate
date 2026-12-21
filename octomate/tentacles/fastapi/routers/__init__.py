"""Grouped HTTP and WebSocket routers for the FastAPI channel.

Mounted under `/api/trunkline` by `build_fastapi_router`. Native readers may
send an OAuth bearer in the Authorization header to HTTP reads and WebSocket
handshakes with `api:read` for the configured issuer's `/api` resource;
mutations require `api:write`. Browser sessions have first-party read/write
permission. Both credentials share the same ownership and operation checks.
"""

from octomate.tentacles.fastapi.routers.agents import build_agents_router
from octomate.tentacles.fastapi.routers.base import build_fastapi_router
from octomate.tentacles.fastapi.routers.live import build_live_router
from octomate.tentacles.fastapi.routers.system import system_router
from octomate.tentacles.fastapi.routers.threads import build_threads_router

__all__ = [
    "build_agents_router",
    "build_fastapi_router",
    "build_live_router",
    "build_threads_router",
    "system_router",
]
