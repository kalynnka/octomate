"""Keep the HTTP listener available for tentacle startup and shutdown hooks."""

from __future__ import annotations

import socket
from contextlib import AsyncExitStack

import uvicorn
from uvicorn.supervisors import ChangeReload

from octomate.base import Octomate


class Server(uvicorn.Server):
    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.tentacles: AsyncExitStack = AsyncExitStack()

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        if self.should_exit:
            return
        app = self.lifespan.state["octomate"]
        if not isinstance(app, Octomate):
            raise TypeError("The server requires an Octomate application")
        await self.tentacles.enter_async_context(app.run_tentacles())

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        try:
            await self.tentacles.aclose()
        finally:
            await super().shutdown(sockets=sockets)


def run(config: uvicorn.Config) -> None:
    """Serve Octomate, including the same lifecycle in reload subprocesses."""
    # Octomate currently supports one instance with a single worker.
    # TODO: Support replicas by coordinating active runs and tentacle ownership
    # across instances.
    if config.workers > 1 and not config.should_reload:
        raise SystemExit(
            "Octomate requires a single worker for its active runs and tentacles. "
            "Set WEB_CONCURRENCY=1."
        )
    server = Server(config)
    try:
        if config.should_reload:
            with config.bind_socket() as sock:
                ChangeReload(config, target=server.run, sockets=[sock]).run()
        else:
            server.run()
    except KeyboardInterrupt:
        # Match uvicorn.run: captured SIGINT is re-raised after shutdown.
        pass
    if not server.started and not config.should_reload:
        raise SystemExit(3)
