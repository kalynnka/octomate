from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from octomate_cli.main import app
from typer.testing import CliRunner


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))


def test_app_check_defaults_to_applications() -> None:
    with (
        patch.object(
            Path,
            "read_bytes",
            autospec=True,
            return_value=b'{"name":"octomate-desktop","version":"0.1.0"}',
        ) as read,
        patch("octomate_cli.service.urlopen", return_value=app_releases("0.1.1")),
    ):
        result = CliRunner().invoke(app, ["app", "upgrade", "--check"])
    assert result.exit_code == 0, result.output
    read.assert_called_once_with(
        Path("/Applications/Octomate.app/Contents/Resources/app/package.json")
    )
    assert result.stdout.strip() == "0.1.1"


@pytest.fixture
def app_bundle(tmp_path: Path) -> Path:
    bundle = tmp_path / "Octomate.app"
    metadata = bundle / "Contents/Resources/app/package.json"
    metadata.parent.mkdir(parents=True)
    metadata.write_text('{"name":"octomate-desktop","version":"0.1.0-beta.2"}')
    return bundle


def app_releases(*versions: str) -> io.BytesIO:
    releases = []
    for version in versions:
        name = f"Octomate-{version}-macos-arm64.dmg"
        releases.append(
            {
                "tag_name": f"octomate-app-v{version}",
                "draft": version == "3.0.0",
                "prerelease": "-" in version,
                "assets": [{"name": name}, {"name": name + ".sha256"}]
                if version != "2.0.0"
                else [],
            }
        )
    return io.BytesIO(json.dumps(releases).encode())


@pytest.mark.parametrize(
    ("installed", "expected"),
    [
        ("0.1.0-beta.2", "0.2.0-beta.10"),
        ("0.1.0-rc.1", "0.1.0-rc.2"),
        ("0.1.0", ""),
    ],
)
def test_app_check_respects_channel_and_complete_assets(
    app_bundle: Path, installed: str, expected: str
) -> None:
    metadata = app_bundle / "Contents/Resources/app/package.json"
    metadata.write_text(json.dumps({"name": "octomate-desktop", "version": installed}))
    releases = app_releases(
        "3.0.0", "2.0.0", "0.2.0-beta.10", "0.2.0-beta.9", "0.1.0-rc.2", "0.0.9"
    )
    with patch("octomate_cli.service.urlopen", return_value=releases) as request:
        result = CliRunner().invoke(
            app, ["app", "upgrade", "--path", str(app_bundle), "--check"]
        )
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == expected
    request.assert_called_once()
    assert not (Path.home() / "Downloads").exists()


@pytest.mark.parametrize(
    ("channel", "expected"),
    [("stable", "0.1.0"), ("rc", "0.2.0-rc.1"), ("beta", "0.3.0-beta.1")],
)
def test_app_channel_shared_between_settings_and_checks(
    app_bundle: Path, channel: str, expected: str
) -> None:
    runner = CliRunner()
    path = ["--path", str(app_bundle)]
    with patch("octomate_cli.service.urlopen") as request:
        assert runner.invoke(app, ["app", "channel", *path]).stdout.strip() == "beta"
        saved = runner.invoke(app, ["app", "channel", channel, *path])
        assert saved.exit_code == 0, saved.output
        assert saved.stdout.strip() == channel
        request.assert_not_called()
    releases = app_releases("0.3.0-beta.1", "0.2.0-rc.1", "0.1.0")
    with patch("octomate_cli.service.urlopen", return_value=releases):
        result = runner.invoke(app, ["app", "upgrade", "--check", *path])
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == expected


def test_app_channel_switch_waits_for_newer_release(app_bundle: Path) -> None:
    runner = CliRunner()
    path = ["--path", str(app_bundle)]
    with patch(
        "octomate_cli.service.urlopen", return_value=app_releases("0.0.9", "0.1.0-rc.1")
    ) as request:
        result = runner.invoke(app, ["app", "upgrade", "--channel", "stable", *path])
        request.assert_called_once()
    assert result.exit_code == 0, result.output
    assert result.stdout == ""
    assert not (Path.home() / "Downloads").exists()
    with patch("octomate_cli.service.urlopen", return_value=app_releases("0.1.0-rc.1")):
        preview = runner.invoke(
            app, ["app", "upgrade", "--check", "--channel", "rc", *path]
        )
    assert preview.stdout.strip() == "0.1.0-rc.1"
    assert runner.invoke(app, ["app", "channel", *path]).stdout.strip() == "stable"
    assert (
        runner.invoke(app, ["app", "upgrade", "--channel", "nightly", *path]).exit_code
        == 2
    )


@pytest.mark.parametrize("outcome", ["verified", "corrupt", "existing"])
def test_app_download_verifies_before_publishing(
    app_bundle: Path, outcome: str
) -> None:
    name = "Octomate-0.1.0-macos-arm64.dmg"
    image = b"disk image"
    checksum = f"{hashlib.sha256(image).hexdigest()}  {name}\n".encode()
    destination = Path.home() / "Downloads" / name
    if outcome == "existing":
        destination.parent.mkdir()
        destination.write_bytes(b"keep")
    responses = [
        io.BytesIO(checksum),
        io.BytesIO(b"bad" if outcome == "corrupt" else image),
    ]
    with (
        patch("octomate_cli.service.urlopen", return_value=app_releases("0.1.0")),
        patch("octomate_cli.app.urlopen", side_effect=responses) as request,
    ):
        result = CliRunner().invoke(app, ["app", "upgrade", "--path", str(app_bundle)])
    assert (
        request.call_args_list[1].args[0]
        == f"https://github.com/kalynnka/octomate/releases/download/octomate-app-v0.1.0/{name}"
    )
    assert result.exit_code == (0 if outcome == "verified" else 1), result.output
    if outcome == "corrupt":
        assert "SHA-256" in result.output
        assert not list(destination.parent.iterdir())
    else:
        assert destination.read_bytes() == (b"keep" if outcome == "existing" else image)
        assert result.stdout.strip() == (
            "" if outcome == "existing" else str(destination)
        )
