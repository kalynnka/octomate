from __future__ import annotations

import asyncio
import socket
from pathlib import Path
from types import TracebackType
from typing import Self
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
import uvicorn
from fastapi import WebSocket
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.responses import JSONResponse
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from octomate.base import Octomate
from octomate.config.base import OctomateConfig
from octomate.config.database import database_settings
from octomate.server import ReplicaAlreadyRunning, Server, run, single_replica
from octomate.tentacles.base import Tentacle
from octomate.types.model import ModelCatalog, ModelMeta
from tests.support.agents import FakeAgent
from tests.support.channels import FakeChannelTentacle
from tests.support.managers import PROJECT_OWNER_ID, a_project, a_registry
from tests.support.users import a_api_key, a_user, auth_config


async def test_hooks_and_mcp_serve_during_tentacle_entry_and_exit(
    in_memory_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    entered: list[str] = []
    exited: list[str] = []
    ready = asyncio.Event()
    app = Octomate(config=OctomateConfig(auth=auth_config()))
    user = await a_user("lu")
    await a_api_key(user, "test-token")

    @app.post("/test-hook")
    async def hook() -> dict[str, bool]:
        return {"ok": True}

    @app.websocket("/test-stream")
    async def stream(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_text(await websocket.receive_text())
        await websocket.close()

    @app.websocket("/test-denied")
    async def denied(websocket: WebSocket) -> None:
        await websocket.send_denial_response(
            JSONResponse({"detail": "Unauthorized"}, 401)
        )

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"

        class CallbackAgent(FakeAgent):
            async def __aenter__(self) -> Self:
                async with httpx2.AsyncClient(base_url=url, trust_env=False) as client:
                    response = await client.post("/test-hook")
                    assert response.json() == {"ok": True}
                async with Client(
                    StreamableHttpTransport(
                        f"{url}/mcp",
                        headers={"Authorization": "Bearer test-token"},
                        httpx_client_factory=lambda headers=None, timeout=None, auth=None, follow_redirects=False: (
                            httpx2.AsyncClient(
                                headers=headers,
                                timeout=timeout,
                                auth=auth,
                                follow_redirects=follow_redirects,
                                trust_env=False,
                            )
                        ),
                    ),
                    mode="legacy",
                ) as mcp:
                    assert await mcp.list_tools()
                self.deps.providers.register_models(
                    self.id,
                    ModelCatalog(
                        {"discovered": ModelMeta()}, default_model="discovered"
                    ),
                )
                entered.append("agent")
                return await super().__aenter__()

            async def __aexit__(
                self,
                exc_type: type[BaseException] | None = None,
                exc_value: BaseException | None = None,
                traceback: TracebackType | None = None,
            ) -> None:
                async with httpx2.AsyncClient(base_url=url, trust_env=False) as client:
                    response = await client.post("/test-hook")
                    assert response.json() == {"ok": True}
                exited.append("agent")
                await super().__aexit__(exc_type, exc_value, traceback)

        class CallbackIntegration(Tentacle):
            async def __aenter__(self) -> Self:
                async with httpx2.AsyncClient(base_url=url, trust_env=False) as client:
                    response = await client.post("/test-hook")
                    assert response.json() == {"ok": True}
                entered.append("integration")
                return self

        class ReadyChannel(FakeChannelTentacle):
            async def probe(self) -> None:
                assert list(app.agents["inkling"].catalog.models) == ["discovered"]
                async with httpx2.AsyncClient(base_url=url, trust_env=False) as client:
                    response = await client.post("/test-hook")
                    assert response.json() == {"ok": True}
                await super().probe()
                entered.append("channel")
                ready.set()

            async def __aexit__(
                self,
                exc_type: type[BaseException] | None = None,
                exc: BaseException | None = None,
                traceback: TracebackType | None = None,
            ) -> None:
                exited.append("channel")
                await super().__aexit__(exc_type, exc, traceback)

        app.connect(ReadyChannel(octomate=app))
        app.connect(CallbackAgent(octomate=app, injected_models={}))
        app.connect(CallbackIntegration(id="integration", octomate=app))
        server = Server(
            uvicorn.Config(app, lifespan="on", ws="websockets-sansio", log_config=None)
        )
        serving = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            await asyncio.wait_for(ready.wait(), timeout=10)
            assert set(entered[:2]) == {"agent", "integration"}
            assert entered[2:] == ["channel"]
            with pytest.raises(InvalidStatus) as rejection:
                async with connect(
                    f"{url.replace('http://', 'ws://')}/test-denied", proxy=None
                ):
                    pytest.fail("Unauthorized WebSocket was accepted")
            assert rejection.value.response.status_code == 401
            async with connect(
                f"{url.replace('http://', 'ws://')}/test-stream", proxy=None
            ) as websocket:
                await websocket.send("stream event")
                assert await websocket.recv() == "stream event"
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, timeout=10)

    assert exited == ["channel", "agent"]
    assert not server.lifespan.error_occurred
    assert "ASGI callable returned without completing handshake" not in caplog.text


@pytest.mark.parametrize("failure", ["error", "timeout"])
async def test_failed_tentacle_does_not_prevent_other_starts(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    class FailingAgent(FakeAgent):
        async def __aenter__(self) -> Self:
            if failure == "timeout":
                await asyncio.Event().wait()
            raise RuntimeError("startup failed")

    app = Octomate()
    agent = FakeAgent(octomate=app)
    app.connect(FailingAgent(id="failing", octomate=app))
    app.connect(agent)
    monkeypatch.setattr("octomate.base.TENTACLE_START_TIMEOUT", 0.05)

    async with app.run_tentacles():
        assert agent.routes(agent.catalog)
    assert agent.routes(agent.catalog) == []


async def test_api_startup_failure_does_not_enter_tentacles() -> None:
    app = Octomate()
    server = Server(
        uvicorn.Config(app, lifespan="on", ws="websockets-sansio", log_config=None)
    )
    with (
        patch.object(
            app.deferred_actions,
            "expire_live",
            new=AsyncMock(side_effect=RuntimeError("fail")),
        ),
        patch.object(app, "run_tentacles") as tentacles,
        pytest.raises(SystemExit, match="3"),
    ):
        await server.serve()

    tentacles.assert_not_called()
    assert server.lifespan.should_exit
    assert not server.started


async def test_bind_failure_does_not_enter_tentacles(
    in_memory_engine: AsyncEngine,
) -> None:
    app = Octomate()
    with socket.socket() as sock, patch.object(app, "run_tentacles") as tentacles:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        server = Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=sock.getsockname()[1],
                lifespan="on",
                ws="websockets-sansio",
                log_config=None,
            )
        )
        with pytest.raises(SystemExit, match="3"):
            await server.serve()

    tentacles.assert_not_called()
    assert not server.started
    assert server.lifespan.shutdown_event.is_set()
    assert not server.lifespan.error_occurred


def test_replica_lock_follows_the_sqlite_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    database = tmp_path / "shared data.db"
    database.touch()
    alias = tmp_path / "alias.db"
    alias.symlink_to(database)
    monkeypatch.setattr(
        database_settings, "db_url", "sqlite+aiosqlite:///shared data.db"
    )
    config = uvicorn.Config("octomate.app:create_app", factory=True, port=9123)
    with single_replica(), patch.object(Server, "run") as serve:
        for url in (
            f"sqlite+aiosqlite:///{alias}",
            f"sqlite+aiosqlite:///{database.as_uri()}?uri=true",
        ):
            monkeypatch.setattr(database_settings, "db_url", url)
            with pytest.raises(ReplicaAlreadyRunning, match="already using"):
                run(config)
        serve.assert_not_called()
        monkeypatch.setattr(database_settings, "db_url", "sqlite+aiosqlite:///other.db")
        Server(config).run_worker()
        serve.assert_called_once()
    monkeypatch.setattr(database_settings, "db_url", f"sqlite+aiosqlite:///{database}")
    with single_replica():
        assert database.stat().st_size == 0


def test_multiple_workers_are_rejected_before_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WEB_CONCURRENCY", "2")
    config = uvicorn.Config("octomate.app:create_app", factory=True)
    with (
        patch.object(config, "bind_socket") as bind_socket,
        pytest.raises(SystemExit, match="WEB_CONCURRENCY=1"),
    ):
        run(config)
    bind_socket.assert_not_called()


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("interrupted", [False, True])
def test_reload_uses_the_octomate_server(workers: int, interrupted: bool) -> None:
    config = uvicorn.Config(
        "octomate.app:create_app",
        factory=True,
        reload=True,
        workers=workers,
    )
    with (
        patch("octomate.server.Server") as server_type,
        patch("octomate.server.ChangeReload", autospec=True) as supervisor_type,
        patch.object(config, "bind_socket") as bind_socket,
    ):
        if interrupted:
            supervisor_type.return_value.run.side_effect = KeyboardInterrupt
        try:
            run(config)
        except KeyboardInterrupt:
            pytest.fail("The server runner must handle the shutdown interrupt")

    supervisor_type.assert_called_once_with(
        config,
        target=server_type.return_value.run_worker,
        sockets=[bind_socket.return_value.__enter__.return_value],
    )
    supervisor_type.return_value.run.assert_called_once_with()
    server_type.return_value.run_worker.assert_not_called()
    bind_socket.return_value.__exit__.assert_called_once()


async def test_projects_are_read_without_startup_syncing_files(
    in_memory_engine: AsyncEngine, tmp_path: Path
) -> None:
    project = a_project(tmp_path / "unmounted")
    await a_registry(project)
    app = Octomate()
    async with app.lifespan(app):
        loaded = await app.projects.get(PROJECT_OWNER_ID, name=project.name)
        assert loaded is not None
        assert loaded.id == project.id
        assert loaded.enabled
        await asyncio.sleep(0)
    assert not project.root.exists()
