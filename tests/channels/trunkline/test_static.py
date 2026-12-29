from pathlib import Path

import httpx2
import pytest
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import FastapiChannelConfig, TrunklineConfig
from octomate.tentacles.channel import ChannelTentacle
from octomate.tentacles.fastapi import FastapiTentacle
from octomate.tentacles.trunkline import TrunklineTentacle


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("api_enabled", [False, True])
@pytest.mark.parametrize(
    "static_dir", ["{root}/console-assets", "console-assets", "~/console-assets"]
)
async def test_frontend_uses_the_enabled_trunkline_static_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
    api_enabled: bool,
    static_dir: str,
) -> None:
    directory = tmp_path / "console-assets"
    directory.mkdir()
    (directory / "index.html").write_text("<html>Trunkline</html>")
    (directory / "app.js").write_text("window.trunkline = true;")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    octomate = Octomate()
    if api_enabled:
        octomate.connect(
            FastapiTentacle(
                "fastapi",
                octomate,
                config=FastapiChannelConfig(agents=["codex"]),
                managers=octomate.managers,
            )
        )
    if enabled:
        frontend = TrunklineTentacle(
            "console",
            octomate,
            config=TrunklineConfig.model_validate(
                {"static_dir": static_dir.format(root=tmp_path)}
            ),
        )
        assert frontend.type == frontend.config.type == "web"
        assert not isinstance(frontend, ChannelTentacle)
        octomate.connect(frontend)
    app = octomate
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://test"
    ) as client:
        index = await client.get("/")
        asset = await client.get("/app.js")
        health = await client.get("/api/system/health")
        mcp = await client.post("/mcp", follow_redirects=True)
        assert mcp.history == []
        assert str(mcp.url) == "http://test/mcp"
    assert index.status_code == (200 if enabled else 404)
    assert asset.status_code == index.status_code
    if enabled:
        assert app.url_path_for("console", path="app.js") == "/app.js"
        assert index.text == "<html>Trunkline</html>"
        assert index.headers["x-frame-options"] == "DENY"
        assert index.headers["content-security-policy"] == "frame-ancestors 'none'"
        assert asset.text == "window.trunkline = true;"
    assert health.status_code == (503 if api_enabled else 404)
    assert mcp.status_code == 401


def test_frontend_rejects_a_missing_static_directory(tmp_path: Path) -> None:
    octomate = Octomate()
    octomate.connect(
        TrunklineTentacle(
            "trunkline",
            octomate,
            config=TrunklineConfig(static_dir=tmp_path / "missing"),
        )
    )
    with pytest.raises(RuntimeError, match=r"Directory .* does not exist"):
        octomate.build_middleware_stack()


async def test_a_console_page_reloads_into_the_console(tmp_path: Path) -> None:
    """A thread or control page the console's address names is no file, so a
    browser reloading it is answered with the console. A miss nobody navigated to
    stays a 404 — an unknown API path or asset is never answered with a page."""
    (tmp_path / "index.html").write_text("<html>Trunkline</html>")
    (tmp_path / "app.js").write_text("window.trunkline = true;")
    octomate = Octomate()
    octomate.connect(
        TrunklineTentacle(
            "trunkline",
            octomate,
            config=TrunklineConfig(static_dir=tmp_path),
        )
    )
    page = {"Accept": "text/html,application/xhtml+xml"}
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=octomate), base_url="http://test"
    ) as client:
        thread = await client.get(
            "/threads/01a117fb-8ed6-7b82-be5f-6db7923b94d9", headers=page
        )
        control = await client.get("/control/agents", headers=page)
        consent = await client.get("/auth/authorize", headers=page)
        artifact = await client.get(f"/artifacts/{uuid7()}", headers=page)
        asset = await client.get("/app.js", headers=page)
        missing_asset = await client.get("/missing.js")
        missing_api = await client.get(
            "/api/missing", headers={"Accept": "application/json"}
        )
    assert (thread.status_code, thread.text) == (200, "<html>Trunkline</html>")
    assert (control.status_code, control.text) == (200, "<html>Trunkline</html>")
    assert (consent.status_code, consent.text) == (200, "<html>Trunkline</html>")
    assert (artifact.status_code, artifact.text) == (200, "<html>Trunkline</html>")
    assert thread.headers["x-frame-options"] == "DENY"
    assert control.headers["content-security-policy"] == "frame-ancestors 'none'"
    assert "x-frame-options" not in asset.headers
    assert asset.text == "window.trunkline = true;"
    assert (missing_asset.status_code, missing_api.status_code) == (404, 404)
