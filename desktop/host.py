"""Start the app-owned service and return its session over Electron's private pipe."""

import json
import socket
import sys
from email.utils import parsedate_to_datetime
from http.cookies import SimpleCookie

import uvicorn
from fastapi import Response
from starlette.datastructures import URL

from octomate import Octomate
from octomate.auth import session_cookies
from octomate.managers.auth import AuthManager
from octomate.server import Server


class DesktopServer(Server):
    def __init__(
        self, app: Octomate, pipe: socket.socket, username: str | None
    ) -> None:
        if app.auth is None or not app.auth.config.local.enabled:
            raise ValueError("Desktop requires auth.local.enabled")
        super().__init__(
            uvicorn.Config(
                app,
                host=str(app.config.host),
                port=app.config.port,
                lifespan="on",
                ws="websockets-sansio",
                log_level=app.config.logging.level.lower(),
            )
        )
        self.auth: AuthManager = app.auth
        self.pipe: socket.socket = pipe
        self.username: str | None = username

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets)
        if self.should_exit:
            return

        if self.username is not None:
            await self.auth.local_owner(create_as=self.username)
        tokens = await self.auth.login(local=True)

        response = Response()
        session_cookies(response, tokens, self.auth)
        url = str(URL(scheme="http", hostname=self.config.host, port=self.config.port))
        cookies = []
        for header in response.headers.getlist("set-cookie"):
            [cookie] = SimpleCookie(header).values()
            cookies.append(
                {
                    "url": url,
                    "name": cookie.key,
                    "value": cookie.value,
                    "path": cookie["path"],
                    "httpOnly": bool(cookie["httponly"]),
                    "secure": bool(cookie["secure"]),
                    "sameSite": cookie["samesite"],
                    "expirationDate": parsedate_to_datetime(
                        cookie["expires"]
                    ).timestamp(),
                }
            )
        with self.pipe:
            self.pipe.sendall(json.dumps({"url": url, "cookies": cookies}).encode())


if __name__ == "__main__":
    # Importing the deployment factory reads the installation's configuration.
    from octomate.app import create_app

    pipe = socket.socket(fileno=3)
    pipe.set_inheritable(False)
    username = sys.argv[1] if len(sys.argv) > 1 else None
    DesktopServer(create_app(), pipe, username).run()
