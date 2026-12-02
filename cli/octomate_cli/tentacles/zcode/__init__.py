"""ZCode driven ACP and read-only native observation entry points."""

import asyncio
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import httpx2
import typer

from octomate_cli.auth import LoginRequired
from octomate_cli.tentacles.zcode.extension import extension_typer
from octomate_cli.tentacles.zcode.mcp import mcp_typer
from octomate_cli.tentacles.zcode.native import serve as serve_native
from octomate_cli.tentacles.zcode.observe import relay

zcode_typer = typer.Typer(
    help="Connect driven and observed ZCode sessions.", no_args_is_help=True
)
zcode_typer.add_typer(mcp_typer, name="mcp")
zcode_typer.add_typer(extension_typer, name="extension")


@zcode_typer.command("observe", hidden=True)
def observe(
    url: Annotated[str | None, typer.Option(help="Octomate base URL.")] = None,
    agent: Annotated[str, typer.Option(help="Configured ZCode tentacle id.")] = "zcode",
) -> None:
    """Relay read-only extension observations using the local CLI login."""
    try:
        asyncio.run(relay(url, agent))
    except (OSError, ValueError, LoginRequired, httpx2.HTTPError) as error:
        # Avoid rich traceback locals containing observed messages or credentials.
        typer.echo(
            f"ZCode observer failed ({type(error).__name__}); check CLI login, runtime and journal access.",
            err=True,
        )
        raise typer.Exit(1) from None


@zcode_typer.command("app-server")
def app_server(
    command: Annotated[str, typer.Option(help="Existing ZCode executable or Node.js.")],
    arg: Annotated[
        list[str] | None,
        typer.Option(help="Runtime argument before app-server; repeat as needed."),
    ] = None,
    url: Annotated[str | None, typer.Option(help="Octomate base URL.")] = None,
    agent: Annotated[str, typer.Option(help="Configured ZCode tentacle id.")] = "zcode",
) -> None:
    """Wrap native stdio with read-only observation. Does not attach a running process."""
    try:
        result = asyncio.run(serve_native(command, arg or [], url, agent))
    except (
        OSError,
        ValueError,
        LoginRequired,
        httpx2.HTTPError,
        ExceptionGroup,
    ) as error:
        # Avoid rich traceback locals containing observed messages or credentials.
        typer.echo(
            f"ZCode app-server failed ({type(error).__name__}); check CLI login, runtime and journal access.",
            err=True,
        )
        raise typer.Exit(1) from None
    raise typer.Exit(result)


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
