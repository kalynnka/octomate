"""Keep the HTTP listener available for tentacle startup and shutdown hooks."""

from __future__ import annotations

import fcntl
import socket
from collections.abc import Generator
from contextlib import AsyncExitStack, contextmanager
from pathlib import Path
from urllib.parse import unquote, urlsplit

import uvicorn
from sqlalchemy.engine import make_url
from sqlalchemy.util import asbool
from uvicorn.supervisors import ChangeReload

from octomate.base import Octomate
from octomate.config.database import database_settings


class ReplicaAlreadyRunning(SystemExit):
    """Another Octomate process owns this database."""


@contextmanager
def single_replica() -> Generator[None]:
    """Claim a file-backed SQLite deployment before any startup writes."""
    url = make_url(database_settings.db_url)
    filename = url.database
    if url.get_backend_name() != "sqlite" or not filename or filename == ":memory:":
        yield
        return
    if filename.startswith("file:") and asbool(url.query.get("uri")):
        filename = unquote(urlsplit(filename).path)
        if filename == ":memory:" or url.query.get("mode") == "memory":
            yield
            return
    database = Path(filename).resolve()
    # Keep the inode across launches. Closing the descriptor releases ownership.
    with database.with_name(database.name + ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ReplicaAlreadyRunning(
                f"Another Octomate service is already using {database}."
            ) from None
        yield


class Server(uvicorn.Server):
    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.tentacles: AsyncExitStack = AsyncExitStack()

    def run_worker(self, sockets: list[socket.socket] | None = None) -> None:
        # The serving process must own the lock even if its reload supervisor exits.
        with single_replica():
            self.run(sockets=sockets)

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
                ChangeReload(config, target=server.run_worker, sockets=[sock]).run()
        else:
            server.run_worker()
    except KeyboardInterrupt:
        # Match uvicorn.run: captured SIGINT is re-raised after shutdown.
        pass
    if not server.started and not config.should_reload:
        raise SystemExit(3)
