import asyncio
import json
import socket

import httpx2
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from desktop.host import DesktopServer
from octomate import Octomate
from octomate.config import OctomateConfig
from tests.support.users import auth_config


def test_desktop_requires_local_auth() -> None:
    app = Octomate(config=OctomateConfig(auth=auth_config()))
    parent, child = socket.socketpair()
    with parent, child, pytest.raises(ValueError, match=r"auth\.local\.enabled"):
        DesktopServer(app, child, "alice")


async def test_desktop_hands_session_only_to_parent(
    in_memory_engine: AsyncEngine,
) -> None:
    auth = auth_config()
    auth.local.enabled = True
    parent, child = socket.socketpair()
    with parent, child, socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        app = Octomate(config=OctomateConfig(auth=auth, port=port))
        server = DesktopServer(app, child, "alice")
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            parent.settimeout(10)
            with parent.makefile("rb") as stream:
                handoff = json.loads(await asyncio.to_thread(stream.read))
            assert handoff["url"] == f"http://127.0.0.1:{port}"
            cookies = handoff["cookies"]
            assert {(c["name"], c["path"]) for c in cookies} == {
                ("octomate_access", "/api"),
                ("octomate_access", "/oauth"),
                ("octomate_refresh", "/api"),
            }
            jar = httpx2.Cookies()
            for cookie in cookies:
                assert cookie["url"] == handoff["url"]
                assert cookie["httpOnly"]
                assert cookie["sameSite"] == "strict"
                jar.set(cookie["name"], cookie["value"], path=cookie["path"])
            async with httpx2.AsyncClient(
                base_url=handoff["url"], trust_env=False
            ) as client:
                assert (await client.get("/api/auth/me")).status_code == 401
                client.cookies.update(jar)
                assert (await client.get("/api/auth/me")).json()["username"] == "alice"
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, timeout=10)
