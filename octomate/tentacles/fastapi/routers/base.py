"""Root FastAPI router assembly, composing the grouped domain routers."""

from fastapi import APIRouter

from octomate.base import Octomate
from octomate.tentacles.fastapi.base import FastapiTentacle
from octomate.tentacles.fastapi.routers.agents import build_agents_router
from octomate.tentacles.fastapi.routers.live import build_live_router
from octomate.tentacles.fastapi.routers.system import system_router
from octomate.tentacles.fastapi.routers.threads import build_threads_router


def build_fastapi_router(
    octomate: Octomate,
    *,
    channel_id: str,
) -> APIRouter:
    """Build the HTTP and live WebSocket router bound to a registered FastapiTentacle."""
    registered = octomate.channels.get(channel_id)
    if not isinstance(registered, FastapiTentacle):
        raise ValueError(
            f"FastAPI router requires a registered FastapiTentacle at {channel_id!r}"
        )

    router = APIRouter(prefix="/api/trunkline", tags=[registered.type])
    router.include_router(system_router)
    router.include_router(build_agents_router(registered))
    router.include_router(build_threads_router(registered))
    router.include_router(build_live_router(registered))
    return router
