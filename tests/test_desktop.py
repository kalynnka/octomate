import asyncio
import json
import socket
from pathlib import Path

import httpx2
import pytest
from octomate_protocol.config import config_home
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine

from desktop.host import DesktopServer, prepare_installation
from octomate import Octomate
from octomate.config import OctomateConfig
from octomate.config.channels import FastapiChannelConfig
from octomate.config.database import DatabaseSettings, database_settings
from octomate.config.habitat import NativeHabitatConfig
from octomate.config.trunkline import TrunklineConfig
from octomate.managers.files import FileManager
from octomate.managers.storages import HostStorageManager
from octomate.tentacles.fastapi import FastapiTentacle
from tests.support.users import auth_config


async def test_data_root_is_independent_of_launch_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "app data"
    root.mkdir()
    monkeypatch.setenv("OCTOMATE_DATA_ROOT", str(root))
    monkeypatch.delenv("OCTOMATE_HOME")
    monkeypatch.delenv("OCTOMATE_DB_URL")
    for cwd in (tmp_path, root):
        monkeypatch.chdir(cwd)
        assert config_home() == root / "config"
        assert make_url(DatabaseSettings().db_url).database == str(root / "octomate.db")
        storage = HostStorageManager()
        assert storage.volumes_dir == root / "volumes"
        assert storage.get(tmp_path / "external").path == tmp_path / "external"
    await FileManager().storage.write("attachment", b"contents")
    assert (root / "files" / "attachment").read_bytes() == b"contents"

    monkeypatch.setenv("OCTOMATE_HOME", str(tmp_path / "custom"))
    monkeypatch.setenv("OCTOMATE_DB_URL", "sqlite+aiosqlite:///:memory:")
    assert config_home() == tmp_path / "custom"
    assert DatabaseSettings().db_url == "sqlite+aiosqlite:///:memory:"


def test_prepare_fresh_installation_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "app data"
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setenv("OCTOMATE_DATA_ROOT", str(root))
    monkeypatch.delenv("OCTOMATE_HOME")
    monkeypatch.delenv("OCTOMATE_DB_URL")
    monkeypatch.setattr(
        OctomateConfig,
        "model_config",
        {**OctomateConfig.model_config, "env_file": ".env"},
    )
    monkeypatch.setattr(database_settings, "db_url", DatabaseSettings().db_url)
    database = root / "octomate.db"
    assert make_url(database_settings.db_url).database == str(database)
    static_dir = tmp_path / "web"
    static_dir.mkdir()
    (static_dir / "index.html").write_text("Octomate")
    prepare_installation(static_dir)
    config = OctomateConfig()
    assert config.auth is not None
    assert config.auth.local.enabled
    assert isinstance(config.habitats["native"], NativeHabitatConfig)
    assert config.tentacles == {
        "trunkline": FastapiChannelConfig(agents=[]),
        "ui": TrunklineConfig(static_dir=static_dir),
    }
    assert database.stat().st_size > 0
    assert (root / ".env").stat().st_mode & 0o077 == 0
    original = (root / ".env").read_bytes()
    (config_home() / "octomate.yaml").write_text("port: 9001\n")
    prepare_installation(static_dir)
    assert (root / ".env").read_bytes() == original
    assert OctomateConfig().port == 9001


def test_setup_does_not_adopt_an_existing_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOMATE_DATA_ROOT", str(tmp_path))
    monkeypatch.delenv("OCTOMATE_HOME")
    database = tmp_path / "octomate.db"
    database.write_bytes(b"existing installation")
    prepare_installation(tmp_path)
    assert database.read_bytes() == b"existing installation"
    assert not config_home().exists()
    assert not (tmp_path / ".env").exists()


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
        app.connect(
            FastapiTentacle("trunkline", app, config=FastapiChannelConfig(agents=[]))
        )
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
                assert (await client.get("/api/trunkline/routes")).json() == []
                sent = await client.post(
                    "/api/trunkline/threads/test/messages",
                    json={"text": "hello"},
                    headers={"X-Octomate-Request": "1"},
                )
                assert sent.status_code == 422
                assert "Configure an agent" in sent.json()["detail"]
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, timeout=10)
