"""Command registration for the deepseek tentacle; stream clients load only when tailing."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Annotated
from uuid import UUID

import typer

from octomate_cli.config import CLISettings, cli_settings
from octomate_cli.history import resolve_import_options, run_import_cli
from octomate_cli.tentacles.deepseek.config import DEFAULT_DSH_URL, DSH_URL_ENV
from octomate_cli.tentacles.deepseek.hooks import (
    DEEPSEEK_HOOK_PATH,
    DEEPSEEK_STREAM_PATH,
    hooks_typer,
    stream_url_for,
)
from octomate_cli.tentacles.deepseek.mcp import mcp_typer
from octomate_cli.transcripts import upload_transcripts

deepseek_typer = typer.Typer(
    help="Operate the native dsh (DeepSeek Harness) integration.",
    no_args_is_help=True,
)
deepseek_typer.add_typer(hooks_typer, name="hooks")
deepseek_typer.add_typer(mcp_typer, name="mcp")


@deepseek_typer.command("upload")
def upload(
    conversation: Annotated[
        UUID, typer.Option(help="The conversation the session is driven for.")
    ],
    path: Annotated[
        Path, typer.Option(help="The session's exported JSONL transcript path.")
    ],
) -> None:
    """Upload an exported DeepSeek JSONL transcript, not a compressed dsh log."""
    asyncio.run(upload_transcripts(conversation, path, hook_path=DEEPSEEK_HOOK_PATH))


@deepseek_typer.command("tail")
def tail(
    session: Annotated[str, typer.Option(help="Native session id to stream.")],
    path: Annotated[
        Path,
        typer.Option(
            help="The session log's path on this machine — a recorded label; "
            "the tail reads the gateway, never this file."
        ),
    ] = Path(""),
    url: Annotated[
        str | None,
        typer.Option(
            help="Octomate stream URL (ws://<host>:<port>/hooks/deepseek/stream); "
            f"defaults to one derived from ${CLISettings.env('url')}."
        ),
    ] = None,
    cwd: Annotated[
        str,
        typer.Option(
            help="Directory the session runs in; files its thread under a project."
        ),
    ] = "",
    dsh_url: Annotated[
        str | None,
        typer.Option(
            help="This machine's dsh gateway; defaults to "
            f"${DSH_URL_ENV}, cli.toml's deepseek.url, or {DEFAULT_DSH_URL}. Use a launch URL with its "
            "token, or set DSH_LAUNCH_TOKEN in the tail process environment."
        ),
    ] = None,
) -> None:
    """Stream a native dsh session's events to Octomate, read from this
    machine's dsh gateway rather than the zstd-framed log file.

    Spawned per session by the launcher hook; safe to run by hand for a
    backfill — the server states where the session resumes, so re-running
    never duplicates. Reads the hook credential — and, absent `--url`, the
    server's address — from the environment, like every hook client does.
    """
    if url is None:
        base = cli_settings().url
        if base is None:
            raise typer.BadParameter(
                f"no --url given, {CLISettings.env('url')} is unset, and no cli.toml "
                "names a url — one of them must say where Octomate is"
            )
        url = stream_url_for(base.rstrip("/") + DEEPSEEK_HOOK_PATH)
    if dsh_url is None:
        dsh_url = (
            os.environ.get(DSH_URL_ENV)
            or cli_settings().deepseek.url
            or DEFAULT_DSH_URL
        )
    from octomate_cli.streaming.deepseek import main  # websockets; only when tailing

    main(
        session_id=session,
        transcript_path=path,
        url=url,
        cwd=cwd,
        dsh_url=dsh_url,
    )


@deepseek_typer.command("import")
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
    dsh_url: Annotated[
        str | None,
        typer.Option(
            help=f"Local DSH gateway URL; defaults to ${DSH_URL_ENV}, cli.toml, or {DEFAULT_DSH_URL}."
        ),
    ] = None,
    profile_dir: Annotated[
        Path | None,
        typer.Option("--dir", help="Override local DSH home directory."),
    ] = None,
    json_output: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Emit newline-delimited JSON progress updates on stdout.",
        ),
    ] = False,
) -> None:
    """Bulk-import local DeepSeek (dsh) conversations into Octomate."""
    base, since_dt = resolve_import_options(url, since)
    from octomate_cli.tentacles.deepseek.history import (  # websockets; only when importing
        import_sessions,
    )

    run_import_cli(
        "deepseek",
        run=lambda on_progress: import_sessions(
            base_url=base,
            since=since_dt,
            concurrency=concurrency,
            token=token or cli_settings().token,
            dsh_url=dsh_url,
            profile_dir=profile_dir,
            on_progress=on_progress,
        ),
        json_output=json_output,
    )


__all__ = ["DEEPSEEK_HOOK_PATH", "DEEPSEEK_STREAM_PATH", "deepseek_typer"]
