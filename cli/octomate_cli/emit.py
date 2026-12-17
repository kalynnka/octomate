"""Forward a native session's hook payload from stdin to Octomate's hook router.

Both agents' installers write `command` hooks that run this script — Codex because it
has no `http` hook handler at all, Claude so the settings file stays free of hosts and
credentials: with no `--url` pinned, the router's address is resolved when the hook
fires, from `OCTOMATE_CLI_URL` or the client config file, and switching servers is an
environment switch, not a re-install. The transport is HTTP either way: this only
carries stdin to the router at `<base>{--path}`.

Run by absolute path, never as `python -m octomate...`, and imports nothing from
octomate. Both matter: `octomate/__init__.py` builds `Octomate`, which pulls in
pydantic-ai and costs ~1.9s to import — per hook, on a handler the session blocks on,
several times a turn. Codex session names come from the local session index
without starting an app-server or reading turn history.

Keep server-package imports out of this script. The environment variable names,
the hook path, and the client-config resolution below are duplicated
from `octomate_cli/config.py` and `octomate_cli/tentacles/codex/hooks.py` for the same
reason — this module cannot import them without paying for a package. Change them
together; the tests hold the copies to the canonical ones.
"""

from __future__ import annotations

import os
import sys
import tomllib
import urllib.error
import urllib.request
from mmap import ACCESS_READ, mmap
from pathlib import Path
from urllib.parse import urlsplit

from octomate_protocol.hooks import NativeHookEvent
from pydantic import BaseModel, ValidationError

TOKEN_ENV = "OCTOMATE_CLI_TOKEN"
OCTOMATE_URL_ENV = "OCTOMATE_CLI_URL"
CODEX_HOOK_PATH = "/hooks/codex"
HOOK_TIMEOUT = 10

USAGE = "usage: emit.py --path <hook-path> [--url <hook-url>]"


class CodexSessionIndexEntry(BaseModel):
    id: str
    thread_name: str


def config_files() -> tuple[Path, Path]:
    """Project scope first, then user scope — hooks run with cwd at the directory the
    session lives in, so `./.octomate/cli.toml` is that project's own override."""
    return (
        Path.cwd() / ".octomate" / "cli.toml",
        Path.home() / ".config" / "octomate" / "cli.toml",
    )


def file_config(path: Path) -> dict[str, str]:
    """One file's table, `{}` when absent. A file that does not parse is reported and
    treated as absent: this runs on the blocking path of someone's session, where a
    traceback helps nobody."""
    try:
        text = path.read_text()
    except OSError:
        return {}
    try:
        table = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        print(f"octomate: ignoring unparseable {path}: {error}", file=sys.stderr)
        return {}
    return {key: value for key, value in table.items() if isinstance(value, str)}


def resolved(key: str, env: str, tables: list[dict[str, str]]) -> str | None:
    """The client's precedence: the environment, then the config files in scope
    order."""
    value = os.environ.get(env)
    if value:
        return value
    for table in tables:
        if from_file := table.get(key):
            return from_file
    return None


def codex_session_name(session_id: str) -> str | None:
    """Codex appends renames, so the last valid match wins even if cleared."""
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        with (home / "session_index.jsonl").open("rb") as file:
            size = file.seek(0, os.SEEK_END)
            if not size or not session_id:
                return None
            index = mmap(file.fileno(), size, access=ACCESS_READ)
    except FileNotFoundError:
        return None
    except OSError as error:
        print(
            f"octomate: session name lookup for {session_id} failed: {error}",
            file=sys.stderr,
        )
        return None

    with index:
        key = session_id.encode()
        end = size
        while (offset := index.rfind(key, 0, end)) != -1:
            end = index.rfind(b"\n", 0, offset) + 1
            index.seek(end)
            try:
                entry = CodexSessionIndexEntry.model_validate_json(index.readline())
            except ValidationError:
                continue
            if entry.id == session_id:
                return entry.thread_name.strip() or None
    return None


def main(url: str, token: str | None) -> int:
    payload = NativeHookEvent.model_validate_json(sys.stdin.read())
    if not token:
        # OAuth loads only when the lightweight API-key path has no credential.
        from httpx2 import HTTPError

        from octomate_cli.auth import bearer

        try:
            credential = bearer(url, None)
        except (RuntimeError, ValueError, HTTPError, OSError) as error:
            print(f"octomate: {error}", file=sys.stderr)
            return 1
        token = credential.get_secret_value() if credential is not None else None
    if not token:
        print(
            f"octomate: no credential — {TOKEN_ENV} is unset and the "
            "client config holds none, so this session is not being ingested. "
            "Run `octomate login` or `octomate configure --token <api-token>`.",
            file=sys.stderr,
        )
        return 1

    if (
        urlsplit(url).path == CODEX_HOOK_PATH
        and payload.agent_id is None
        and payload.hook_event_name in {"SessionStart", "UserPromptSubmit", "Stop"}
        and not payload.session_name
        and (name := codex_session_name(payload.session_id))
    ):
        payload.session_name = name

    request = urllib.request.Request(
        url,
        data=payload.model_dump_json(exclude_unset=True).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=HOOK_TIMEOUT) as response:
            answer = response.read().decode()
    except (urllib.error.URLError, OSError) as error:
        # Report and get out of the way. A session is a person's own work, and Octomate
        # only observes it; an ingest that cannot deliver must not take the turn down
        # with it.
        print(f"octomate: hook delivery to {url} failed: {error}", file=sys.stderr)
        return 1
    if (
        payload.hook_event_name == "PreToolUse"
        and urlsplit(url).path != CODEX_HOOK_PATH
    ):
        # Claude reads a PreToolUse hook's stdout as its decision: the router's answer
        # is the call's input with its session stamped in.
        print(answer)
    return 0


if __name__ == "__main__":
    args = sys.argv[1:]
    path: str | None = None
    url: str | None = None
    while args:
        flag = args.pop(0)
        if flag == "--path" and args:
            path = args.pop(0)
        elif flag == "--url" and args:
            url = args.pop(0)
        else:
            print(USAGE, file=sys.stderr)
            raise SystemExit(2)
    # `--url` alone is the previous generation's installed form; honoring it keeps
    # hooks written before `--path` existed delivering until their next re-install.
    if path is None and url is None:
        print(USAGE, file=sys.stderr)
        raise SystemExit(2)
    tables = [file_config(candidate) for candidate in config_files()]
    if url is None:
        base = resolved("url", OCTOMATE_URL_ENV, tables)
        url = base.rstrip("/") + str(path) if base else None
    if url is None:
        print(
            f"octomate: no target — {OCTOMATE_URL_ENV} is unset, the client config "
            "names no url, and no --url was pinned. This session is not being "
            "ingested; run `octomate configure`.",
            file=sys.stderr,
        )
        status = 1
    else:
        status = main(url, resolved("token", TOKEN_ENV, tables))
    if path is None or path == CODEX_HOOK_PATH:
        # Codex reads stdout as the hook's decision; an empty object decides nothing,
        # which is what an observer should do. A Claude hook's stdout is injected into
        # the turn's context instead, so on Claude's path silence is the only correct
        # answer.
        print("{}")
    raise SystemExit(status)
