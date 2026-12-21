"""Static file serving for the compiled Trunkline web console."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar

from fastapi.staticfiles import StaticFiles
from rich.style import Style
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import Response
from starlette.types import ASGIApp, Scope

from octomate.config.trunkline import TrunklineConfig
from octomate.tentacles.base import Tentacle


class ConsoleFiles(StaticFiles):
    """The console's build, served at `/`.

    A browser asking for a path that names no file is asking for one of the
    console's own pages — the thread or control page its address names — so it is
    answered with `index.html`, and a reload or a shared link opens where it
    points. Any other miss stays a 404, so an unknown API path is never answered
    with a page.
    """

    async def get_response(self, path: str, scope: Scope) -> Response:
        try:
            response = await super().get_response(path, scope)
        except HTTPException as missing:
            accept = Headers(scope=scope).get("accept", "")
            if missing.status_code != 404 or "text/html" not in accept:
                raise
            response = await super().get_response("index.html", scope)
        if response.headers.get("content-type", "").startswith("text/html"):
            response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
            response.headers["X-Frame-Options"] = "DENY"
        return response


@dataclass
class TrunklineTentacle(Tentacle):
    """Tentacle that serves the compiled Trunkline web console at `/`."""

    type: ClassVar[str] = "trunkline"
    brand_color: ClassVar[Style | None] = Style(color="#D4621A", bold=True)

    config: TrunklineConfig = field(kw_only=True)

    @property
    def log_names(self) -> tuple[str, ...]:
        return (type(self).__module__,)

    def mounts(self) -> dict[str, ASGIApp]:
        return {"/": ConsoleFiles(directory=self.config.static_dir, html=True)}
