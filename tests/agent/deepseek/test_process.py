"""`DeepseekProcess` against a stand-in `dsh` binary: the arg vector it spawns,
and the `--no-open` negotiation — offered on the first launch, dropped and
retried only when *that* flag is the one this dsh refuses."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from pydantic import HttpUrl, SecretStr
from pydantic_ai.providers.deepseek import DeepSeekProvider
from uuid_utils.compat import uuid7

from tentacles.deepseek.process import (
    NO_OPEN,
    DeepseekProcess,
    HarnessOptionUnsupportedError,
)
from tentacles.deepseek.schema import DeepseekMcpConnection

PORT = 3080
BASE_URL = HttpUrl(f"http://127.0.0.1:{PORT}")


def fake_dsh(
    tmp_path: Path, refuses: str | None = None, token: str | None = None
) -> tuple[Path, Path]:
    """A stand-in `dsh` that appends each launch's argv to a file, prints the
    readiness banner and stays up. Given `refuses`, it instead answers that flag
    the way a `dsh web` too old for it does: commander's one refusal line on
    stderr, then exit. `exec` hands the process to `sleep`, so a SIGTERM from
    `stop` lands on the process that holds the pipes."""
    binary = tmp_path / "dsh"
    argv = tmp_path / "argv.txt"
    refusal = (
        ""
        if refuses is None
        else f"""for arg in "$@"; do
  if [ "$arg" = "{refuses}" ]; then
    echo "error: unknown option '{refuses}'" >&2
    exit 1
  fi
done
"""
    )
    binary.write_text(
        '#!/bin/sh\nif [ "$1" = "--version" ]; then echo 0.1.6-alpha.1; exit; fi\n'
        f'echo "$@" >> {argv}\n'
        f"{refusal}"
        f'echo "dsh web: http://127.0.0.1:{PORT}{"/?token=" + token if token else ""}"\n'
        "exec sleep 30\n"
    )
    binary.chmod(0o755)
    return binary, argv


def launches(argv: Path) -> list[list[str]]:
    return [line.split() for line in argv.read_text().splitlines()]


def process(binary: Path, tmp_path: Path, extra_args: list[str]) -> DeepseekProcess:
    return DeepseekProcess(
        executable=str(binary),
        port=PORT,
        extra_args=extra_args,
        dsh_home=tmp_path / "home",
        ready_timeout=10.0,
    )


async def test_launches_with_patch_before_web_app_options(
    tmp_path: Path,
) -> None:
    binary, argv = fake_dsh(tmp_path)
    dsh = process(binary, tmp_path, ["--patch", "overlay.yml"])
    dsh.additional_dirs = (str(tmp_path),)

    try:
        assert await dsh.start() == BASE_URL
        assert dsh.runtime_home is not None
        owned_home = Path(dsh.runtime_home.name)
        assert owned_home != dsh.dsh_home
        patches = json.loads((owned_home / "driven.json").read_text())
        assert {
            patch["id"]: patch["config"]
            for patch in patches
            if patch["id"]
            in {
                "settings",
                "credentials",
                "session-persistence-jsonl",
                "attachment-local",
                "sandbox-policy",
            }
        } == {
            "settings": {"path": str(dsh.dsh_home / "settings.yaml")},
            "credentials": {"path": str(dsh.dsh_home / ".credentials.yaml")},
            "session-persistence-jsonl": {"root": str(dsh.dsh_home / "sessions")},
            "attachment-local": {"dshHome": str(dsh.dsh_home)},
            "sandbox-policy": {
                "mode": "workspace-write",
                "additionalWritableRoots": [str(tmp_path)],
            },
        }
        assert next(
            patch for patch in patches if patch["id"] == "agent-preset-registry"
        ) == {
            "id": "agent-preset-registry",
            "isolate": {"profileContext": True},
        }
    finally:
        await dsh.stop()

    assert not await asyncio.to_thread(owned_home.exists)
    assert launches(argv) == [
        [
            "web",
            "--patch",
            "overlay.yml",
            "--patch",
            str(owned_home / "driven.json"),
            "--host",
            "127.0.0.1",
            "--port",
            str(PORT),
            NO_OPEN,
        ]
    ]


@pytest.mark.parametrize("authenticated", [True, False])
async def test_mcp_credentials_live_only_in_the_private_driven_patch(
    tmp_path: Path,
    authenticated: bool,
) -> None:
    binary, argv = fake_dsh(tmp_path)
    dsh = process(binary, tmp_path, [])
    conversation_id = uuid7()
    dsh.mcp = DeepseekMcpConnection(
        url="http://core.test/mcp",
        conversation_id=conversation_id,
        bearer=SecretStr("runtime-test-token") if authenticated else None,
    )
    try:
        await dsh.start()
        assert dsh.runtime_home is not None
        private_patch = Path(dsh.runtime_home.name) / "driven.json"
        entries = json.loads(private_patch.read_text())
        [plugin] = [entry["insert"][0] for entry in entries if "insert" in entry]
        assert plugin == {
            "id": "octomate-mcp",
            "name": "@deepseek-ai/dsh-mcp-client",
            "config": {
                "serverName": "octomate",
                "transport": "streamable-http",
                "url": "http://core.test/mcp",
                "headers": {
                    "Authorization": "Bearer runtime-test-token",
                    "X-Octomate-Conversation": str(conversation_id),
                }
                if authenticated
                else {},
                "failOnStartupError": True,
            },
        }
        assert "runtime-test-token" not in argv.read_text()
        assert "runtime-test-token" not in repr(dsh)
        assert not (dsh.dsh_home / "cordis.patch.yml").exists()
    finally:
        await dsh.stop()
    assert not private_patch.exists()


async def test_child_does_not_inherit_server_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOMATE_DB_URL", "server-only-canary")
    monkeypatch.setenv("OCTOMATE__AUTH__SECRET", "server-only-canary")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "provider-canary")
    binary, _ = fake_dsh(tmp_path)
    binary.write_text(
        binary.read_text().replace(
            "#!/bin/sh\n",
            "#!/bin/sh\n"
            '[ -z "${OCTOMATE_DB_URL+x}" ] || exit 2\n'
            '[ -z "${OCTOMATE__AUTH__SECRET+x}" ] || exit 3\n'
            '[ "$DEEPSEEK_API_KEY" = "provider-canary" ] || exit 4\n',
        )
    )
    dsh = process(binary, tmp_path, [])
    try:
        assert await dsh.start() == BASE_URL
    finally:
        await dsh.stop()


async def test_named_key_overrides_inherited_login_without_writing_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "inherited")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://other.invalid")
    binary, argv = fake_dsh(tmp_path)
    binary.write_text(
        binary.read_text().replace(
            'echo "$@"',
            '[ "$DEEPSEEK_API_KEY" = "named-key" ] || exit 2\n'
            '[ "$DEEPSEEK_BASE_URL" = "https://api.deepseek.com/anthropic" ] || exit 3\n'
            'echo "$@"',
        )
    )
    dsh = process(binary, tmp_path, [])
    dsh.provider = DeepSeekProvider(api_key="named-key")
    try:
        assert await dsh.start() == BASE_URL
        assert dsh.runtime_home is not None
        patch = (Path(dsh.runtime_home.name) / "driven.json").read_text()
        assert "named-key" not in patch + argv.read_text() + repr(dsh)
        ids = {entry.get("id") for entry in json.loads(patch)}
        assert "session-persistence-jsonl" in ids
        assert not {"settings", "credentials"} & ids
    finally:
        await dsh.stop()


async def test_a_dsh_refusing_no_open_is_started_again_without_it(
    tmp_path: Path,
) -> None:
    binary, argv = fake_dsh(tmp_path, refuses=NO_OPEN)
    dsh = process(binary, tmp_path, [])

    try:
        assert await dsh.start() == BASE_URL
    finally:
        await dsh.stop()

    first, second = launches(argv)
    assert first[:2] == second[:2] == ["web", "--patch"]
    assert first[3:] == ["--host", "127.0.0.1", "--port", str(PORT), NO_OPEN]
    assert second[3:] == ["--host", "127.0.0.1", "--port", str(PORT)]
    assert not Path(first[2]).parent.exists()
    assert not Path(second[2]).parent.exists()


async def test_a_refused_extra_arg_fails_the_start_without_a_retry(
    tmp_path: Path,
) -> None:
    binary, argv = fake_dsh(tmp_path, refuses="--patch")
    dsh = process(binary, tmp_path, ["--patch"])

    with pytest.raises(HarnessOptionUnsupportedError) as caught:
        await dsh.start()

    # Dropping our own flag would not fix the operator's, so the refusal is
    # reported rather than hidden behind a second identical failure.
    assert caught.value.option == "--patch"
    assert len(launches(argv)) == 1
    assert dsh.runtime_home is None


async def test_a_dsh_that_dies_without_refusing_anything_fails_the_start(
    tmp_path: Path,
) -> None:
    binary = tmp_path / "dsh"
    binary.write_text('#!/bin/sh\necho "boom" >&2\nexit 3\n')
    binary.chmod(0o755)
    dsh = process(binary, tmp_path, [])

    with pytest.raises(RuntimeError, match="exited before reporting a URL"):
        await dsh.start()
    assert dsh.runtime_home is None


@pytest.mark.parametrize("browser_url", [None, "https://dsh.example:8443"])
async def test_launch_url_is_logged_once_without_writing_a_file(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    browser_url: str | None,
) -> None:
    token = "private-launch-token"
    binary, argv = fake_dsh(tmp_path, token=token)
    dsh = process(binary, tmp_path, [])
    dsh.browser_url = HttpUrl(browser_url) if browser_url is not None else None
    caplog.set_level(logging.DEBUG, logger="tentacles.deepseek.process")

    try:
        assert await dsh.start() == BASE_URL
        assert dsh.launch_token is not None
        assert dsh.launch_token.get_secret_value() == token
        assert token not in repr(dsh)
        banners = [
            record
            for record in caplog.records
            if record.getMessage().startswith("dsh web: ")
        ]
        assert len(banners) == 1
        assert banners[0].levelno == logging.INFO
        banner = banners[0].getMessage()
        assert caplog.text.count(token) == 1
        link = urlsplit(banner.split("dsh web: ", 1)[1])
        assert link.netloc == urlsplit(browser_url or str(BASE_URL)).netloc
        assert parse_qs(link.query) == {"token": [token]}
        assert not dsh.dsh_home.exists()
        caplog.clear()
        dsh.capture_diagnostic(f"repeated launch URL: {banner}")
        assert token not in caplog.text
        if browser_url is not None:
            args = launches(argv)[0]
            assert args[args.index("--trusted-host") + 1] == link.netloc
    finally:
        await dsh.stop()
    assert not dsh.dsh_home.exists()
    assert dsh.launch_token is None


@pytest.mark.parametrize(
    ("version", "expected", "level"),
    [
        ("0.3.0-rc.4", "matches Octomate's tested release", logging.INFO),
        ("0.2.1-alpha.2", "differs from Octomate's tested version", logging.WARNING),
        ("unknown", "Could not determine dsh version", logging.WARNING),
    ],
)
async def test_version_matching_is_visible(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    version: str,
    expected: str,
    level: int,
) -> None:
    binary = tmp_path / "dsh"
    binary.write_text(f"#!/bin/sh\necho '{version}'\n")
    binary.chmod(0o755)
    caplog.set_level(logging.DEBUG, logger="tentacles.deepseek.process")
    await process(binary, tmp_path, []).check_version()
    assert expected in caplog.text
    assert [record.levelno for record in caplog.records] == [level]


async def test_version_mismatch_does_not_prevent_launch(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    binary, argv = fake_dsh(tmp_path)
    caplog.set_level(logging.WARNING, logger="tentacles.deepseek.process")
    dsh = process(binary, tmp_path, [])
    try:
        assert await dsh.start() == BASE_URL
        assert dsh.process is not None
        assert dsh.process.returncode is None
        assert len(launches(argv)) == 1
        assert "differs from Octomate's tested version" in caplog.text
    finally:
        await dsh.stop()


async def test_startup_failure_keeps_cause_without_flooding_logs(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    binary = tmp_path / "dsh"
    binary.write_text(
        '#!/bin/sh\nif [ "$1" = "--version" ]; then echo 0.1.6-alpha.1; exit; fi\n'
        'echo "Cannot find module required-plugin" >&2\n'
        'echo "http://127.0.0.1/?token=private-token" >&2\n'
        'i=0; while [ "$i" -lt 300 ]; do echo "    at frame-$i" >&2; i=$((i+1)); done\n'
        "exit 1\n"
    )
    binary.chmod(0o755)
    caplog.set_level(logging.INFO)
    with pytest.raises(RuntimeError) as caught:
        await process(binary, tmp_path, []).start()
    assert str(caught.value) == "dsh web exited before reporting a URL (code 1)"
    (output,) = [r for r in caplog.records if r.levelno == logging.ERROR]
    message = output.getMessage()
    assert "Cannot find module required-plugin" in message
    assert "frame-299" in message
    assert "omitted" in message
    assert len(message.splitlines()) <= 31
    assert "private-token" not in caplog.text
    assert len(caplog.records) <= 2


async def test_successful_startup_and_model_listing_are_debug_diagnostics(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    binary, _ = fake_dsh(tmp_path)
    binary.write_text(
        binary.read_text().replace(
            'echo "dsh web:', 'echo "Loading extensions"\necho "dsh web:'
        )
    )
    dsh = process(binary, tmp_path, [])
    caplog.set_level(logging.DEBUG, logger="tentacles.deepseek.process")
    try:
        assert await dsh.launch(suppress_browser=True) == BASE_URL
        stderr = asyncio.StreamReader()
        stderr.feed_data(
            b"[llm-deepseek-api-key] model listing from "
            b"https://api.deepseek.com/models loaded 2 model(s), skipped 0 row(s)\n"
        )
        stderr.feed_eof()
        await dsh.watch_stderr(stderr)
        assert "Loading extensions" in caplog.text
        assert "loaded 2 model(s)" in caplog.text
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    finally:
        await dsh.stop()
