"""Stable hook dispatcher that forwards to the primary deploy and optionally fans out to a debug checkout.

Installed once into `~/.config/octomate/debug/hook_shim.py` by `scripts/debug_attachment.py install`.
Because the command recorded in Codex/Claude hook configs never changes, toggling debug mode
never requires re-confirming command hooks.

Stdlib-only on purpose: this runs on the blocking path of every native agent hook.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Literal, TypedDict

DEBUG_DIR_ENV = "OCTOMATE_DEBUG_DIR"
DEBUG_TAIL_TMPDIR_ENV = "OCTOMATE_DEBUG_TAIL_TMPDIR"
DEBUG_LOG_ENV = "OCTOMATE_DEBUG_HOOK_LOG"


class PrimaryRuntime(TypedDict):
    python: str
    cli: str
    emit: str
    launch: str


class DebugState(TypedDict):
    enabled: bool
    workspace: str
    debug_config: str
    python: str
    cli: str
    emit: str
    launch: str


def debug_dir() -> Path:
    override = os.environ.get(DEBUG_DIR_ENV)
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "octomate" / "debug"


def debug_log_path() -> Path:
    override = os.environ.get(DEBUG_LOG_ENV)
    if override:
        return Path(override).expanduser()
    return Path(tempfile.gettempdir()) / "octomate-debug-hooks.log"


def debug_tail_tmpdir() -> Path:
    override = os.environ.get(DEBUG_TAIL_TMPDIR_ENV)
    if override:
        return Path(override).expanduser()
    return Path(tempfile.gettempdir()) / "octomate-tail-debug"


def load_primary(root: Path) -> PrimaryRuntime:
    raw = json.loads((root / "primary.json").read_text())
    return PrimaryRuntime(
        python=str(raw["python"]),
        cli=str(raw["cli"]),
        emit=str(raw["emit"]),
        launch=str(raw["launch"]),
    )


def load_debug_state(root: Path) -> DebugState | None:
    path = root / "state.json"
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict) or not raw.get("enabled"):
        return None
    return DebugState(
        enabled=True,
        workspace=str(raw.get("workspace", "")),
        debug_config=str(raw.get("debug_config", "")),
        python=str(raw.get("python", "")),
        cli=str(raw.get("cli", "")),
        emit=str(raw.get("emit", "")),
        launch=str(raw.get("launch", "")),
    )


def debug_env_for(
    state: DebugState, *, tmpdir: Path | None = None
) -> dict[str, str] | None:
    config_path = Path(state["debug_config"])
    if not config_path.is_file():
        return None
    try:
        table = tomllib.loads(config_path.read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return None
    url = table.get("url")
    if not isinstance(url, str) or not url:
        return None
    env = dict(os.environ)
    env["OCTOMATE_CLI_URL"] = url
    token = table.get("token")
    if isinstance(token, str) and token:
        env["OCTOMATE_CLI_TOKEN"] = token
    else:
        env.pop("OCTOMATE_CLI_TOKEN", None)
    if tmpdir is not None:
        tmpdir.mkdir(parents=True, exist_ok=True)
        env["TMPDIR"] = str(tmpdir)
    return env


def spawn_debug_emit(state: DebugState, hook_path: str, payload: bytes) -> None:
    if not (Path(state["python"]).is_file() and Path(state["emit"]).is_file()):
        return
    env = debug_env_for(state)
    if env is None:
        return
    # Unlinked temporary file avoids pipe-buffer deadlocks for large payloads and
    # lets this shim exit immediately without holding Codex/Claude's stdio open.
    with (
        tempfile.TemporaryFile() as stdin_buf,
        debug_log_path().open("ab") as log_file,
    ):
        stdin_buf.write(payload)
        stdin_buf.seek(0)
        subprocess.Popen(
            [state["python"], state["emit"], "--path", hook_path],
            stdin=stdin_buf,
            stdout=subprocess.DEVNULL,
            stderr=log_file,
            env=env,
            start_new_session=True,
        )


def run_debug_launch(
    state: DebugState, hook_path: str, agent: str, payload: bytes
) -> None:
    if not (
        Path(state["python"]).is_file()
        and Path(state["launch"]).is_file()
        and Path(state["cli"]).is_file()
    ):
        return
    # Separate TMPDIR gives the debug tail its own lock and Codex subagent spool
    # without touching octomate_cli business code.
    env = debug_env_for(state, tmpdir=debug_tail_tmpdir())
    if env is None:
        return
    with debug_log_path().open("ab") as log_file:
        subprocess.run(
            [
                state["python"],
                state["launch"],
                "--path",
                hook_path,
                "--agent",
                agent,
                "--octomate",
                state["cli"],
            ],
            input=payload,
            stdout=subprocess.DEVNULL,
            stderr=log_file,
            env=env,
            check=False,
        )


def dispatch(mode: Literal["emit", "launch"], hook_path: str, agent: str) -> int:
    root = debug_dir()
    payload = sys.stdin.buffer.read()
    primary = load_primary(root)
    debug = load_debug_state(root)

    if mode == "emit":
        if debug is not None:
            try:
                spawn_debug_emit(debug, hook_path, payload)
            except OSError:
                pass
        result = subprocess.run(
            [primary["python"], primary["emit"], "--path", hook_path],
            input=payload,
            check=False,
        )
        return result.returncode

    if debug is not None:
        try:
            run_debug_launch(debug, hook_path, agent, payload)
        except OSError:
            pass
    result = subprocess.run(
        [
            primary["python"],
            primary["launch"],
            "--path",
            hook_path,
            "--agent",
            agent,
            "--octomate",
            primary["cli"],
        ],
        input=payload,
        check=False,
    )
    return result.returncode


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="mode", required=True)

    emit_parser = subparsers.add_parser("emit")
    emit_parser.add_argument("--path", required=True, dest="hook_path")

    launch_parser = subparsers.add_parser("launch")
    launch_parser.add_argument("--path", required=True, dest="hook_path")
    launch_parser.add_argument("--agent", default="claude")

    parsed = parser.parse_args()
    return dispatch(parsed.mode, parsed.hook_path, getattr(parsed, "agent", "claude"))


if __name__ == "__main__":
    raise SystemExit(main())
