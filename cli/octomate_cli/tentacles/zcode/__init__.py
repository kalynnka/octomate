"""The ZCode ACP entry point; optional runtime dependencies load on invocation."""

import asyncio
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import typer

from octomate_cli.tentacles.zcode.mcp import mcp_typer

zcode_typer = typer.Typer(help="Connect ZCode through ACP.", no_args_is_help=True)
zcode_typer.add_typer(mcp_typer, name="mcp")


class AccountFamily(StrEnum):
    bigmodel = "bigmodel"
    zai = "zai"


@zcode_typer.command("acp")
def acp(
    command: Annotated[
        str | None,
        typer.Option(
            help="ZCode executable, or Node.js with --arg pointing to zcode.cjs."
        ),
    ] = None,
    arg: Annotated[
        list[str] | None,
        typer.Option(help="Argument before app-server; repeat for each argument."),
    ] = None,
    builtin_config: Annotated[
        Path | None, typer.Option(help="ZCode's bundled provider configuration JSON.")
    ] = None,
    account: Annotated[
        AccountFamily | None,
        typer.Option(
            help="Use the existing individual Coding Plan login. Omit for personal model providers."
        ),
    ] = None,
) -> None:
    """Serve ACP v1 on stdin/stdout using an installed ZCode app-server."""
    # The optional zcode extra owns the ACP and credential dependencies.
    from octomate_cli.tentacles.zcode.runtime import serve

    try:
        asyncio.run(
            serve(
                command, arg or [], builtin_config, account.value if account else None
            )
        )
    except (OSError, ValueError) as error:
        # Typer's rich traceback would expose the runtime environment in locals.
        typer.echo(f"ZCode startup failed: {error}", err=True)
        raise typer.Exit(1) from None
