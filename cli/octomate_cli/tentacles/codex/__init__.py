"""Command registration for the codex tentacle; stream clients load only when tailing."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Annotated
from uuid import UUID

import typer

from octomate_cli.config import CLISettings, cli_settings
from octomate_cli.history import resolve_import_options, run_import_cli
from octomate_cli.tentacles.codex.hooks import (
    CODEX_HOOK_PATH,
    CODEX_STREAM_PATH,
    hooks_typer,
    stream_url_for,
)
from octomate_cli.tentacles.codex.mcp import mcp_typer
from octomate_cli.transcripts import upload_transcripts

codex_typer = typer.Typer(
    help="Operate the native Codex integration.", no_args_is_help=True
)
codex_typer.add_typer(hooks_typer, name="hooks")
codex_typer.add_typer(mcp_typer, name="mcp")


@codex_typer.command("upload")
def upload(
    conversation: Annotated[
        UUID, typer.Option(help="The conversation the session is driven for.")
    ],
    path: Annotated[Path, typer.Option(help="The session's JSONL rollout path.")],
) -> None:
    """Upload new bytes from a Codex session's rollout."""
    asyncio.run(upload_transcripts(conversation, path, hook_path=CODEX_HOOK_PATH))


@codex_typer.command("tail")
def tail(
    session: Annotated[str, typer.Option(help="Native session id to stream.")],
    path: Annotated[
        Path, typer.Option(help="The session's rollout path on this machine.")
    ],
    url: Annotated[
        str | None,
        typer.Option(
            help="Octomate stream URL (ws://<host>:<port>/hooks/codex/stream); "
            f"defaults to one derived from ${CLISettings.env('url')}."
        ),
    ] = None,
    cwd: Annotated[
        str,
        typer.Option(
            help="Directory the session runs in; files its thread under a project."
        ),
    ] = "",
    agent_path: Annotated[
        Path | None,
        typer.Option(
            help="A child rollout to spool for the session's tail — what the "
            "launcher passes through from a SubagentStop hook."
        ),
    ] = None,
) -> None:
    """Stream a native Codex session's rollout to Octomate, raw lines over one socket.

    Spawned per session by the launcher hook; safe to run by hand for a backfill —
    committed turns are skipped server-side, so re-running never duplicates. Reads
    the hook credential — and, absent `--url`, the server's address — from the
    environment, like every hook client does.
    """
    if url is None:
        base = cli_settings().url
        if base is None:
            raise typer.BadParameter(
                f"no --url given, {CLISettings.env('url')} is unset, and no cli.toml "
                "names a url — one of them must say where Octomate is"
            )
        url = stream_url_for(base.rstrip("/") + CODEX_HOOK_PATH)
    from octomate_cli.streaming.codex import (  # watchfiles; only when tailing
        CodexSessionTail,
    )
    from octomate_cli.streaming.files import main

    main(
        agent="codex",
        session_id=session,
        transcript_path=path,
        url=url,
        cwd=cwd,
        agent_path=agent_path,
        tail_type=CodexSessionTail,
    )


@codex_typer.command("import")
def import_history(
    since: Annotated[
        str,
        typer.Option(
            help="History window: `7d`, `30d`, `24h`, `all`, integer days, or ISO date."
        ),
    ] = "7d",
    concurrency: Annotated[
        int,
        typer.Option(
            "--concurrency",
            "-c",
            min=1,
            max=32,
            help="Maximum conversations streamed concurrently.",
        ),
    ] = 8,
    url: Annotated[
        str | None,
        typer.Option(
            help=f"Octomate base URL; defaults to ${CLISettings.env('url')} or cli.toml."
        ),
    ] = None,
    token: Annotated[
        str | None,
        typer.Option(
            help=f"Hook-scoped bearer token; defaults to ${CLISettings.env('token')} or `octomate login`."
        ),
    ] = None,
    profile_dir: Annotated[
        Path | None,
        typer.Option("--dir", help="Override local Codex home directory."),
    ] = None,
    json_output: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Emit newline-delimited JSON progress updates on stdout.",
        ),
    ] = False,
) -> None:
    """Bulk-import local Codex rollouts into Octomate."""
    base, since_dt = resolve_import_options(url, since)
    from octomate_cli.tentacles.codex.history import (  # watchfiles/websockets; only when importing
        import_sessions,
    )

    run_import_cli(
        "codex",
        run=lambda on_progress: import_sessions(
            base_url=base,
            since=since_dt,
            concurrency=concurrency,
            token=token or cli_settings().token,
            profile_dir=profile_dir,
            on_progress=on_progress,
        ),
        json_output=json_output,
    )


__all__ = ["CODEX_HOOK_PATH", "CODEX_STREAM_PATH", "codex_typer"]
