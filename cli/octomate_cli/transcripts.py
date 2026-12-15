"""Upload transcripts from the machine running an agent harness."""

import asyncio
from pathlib import Path
from uuid import UUID

import httpx2
import typer
from octomate_protocol.stream import TranscriptOffsets

from octomate_cli.config import CLISettings, cli_settings

UPLOAD_TIMEOUT = 60


def complete_lines(path: Path, offset: int) -> bytes:
    """The file's complete lines from `offset`. A line still being written stays
    for the next upload."""
    with path.open("rb") as transcript:
        if transcript.seek(0, 2) < offset:
            typer.secho(
                f"octomate: the server keeps {offset} bytes of the conversation's "
                f"transcript, more than {path} holds",
                err=True,
            )
            raise typer.Exit(1)
        transcript.seek(offset)
        rest = transcript.read()
    return rest[: rest.rfind(b"\n") + 1]


async def upload_transcripts(
    conversation: UUID,
    path: Path,
    *,
    hook_path: str,
) -> None:
    """Upload the new complete lines of a session transcript."""
    settings = cli_settings()
    if settings.url is None or settings.token is None:
        raise typer.BadParameter(
            f"${CLISettings.env('url')} and ${CLISettings.env('token')} must say "
            "where Octomate is and who is uploading"
        )
    url = f"{settings.url.rstrip('/')}{hook_path}/transcripts/{conversation}"
    try:
        async with httpx2.AsyncClient(
            headers={"Authorization": f"Bearer {settings.token}"},
            timeout=UPLOAD_TIMEOUT,
        ) as client:
            response = await client.post(f"{url}/offsets", json=[])
            response.raise_for_status()
            kept = TranscriptOffsets.model_validate_json(response.content)
            offset = kept.offsets[conversation]
            data = await asyncio.to_thread(complete_lines, path, offset)
            if data:
                response = await client.post(
                    url,
                    params={"offset": offset, "transcript_id": str(conversation)},
                    headers={"Content-Type": "application/jsonl"},
                    content=data,
                )
                response.raise_for_status()
    except httpx2.HTTPStatusError as error:
        typer.secho(
            f"octomate: {error.request.url} refused the transcript: "
            f"{error.response.status_code} {error.response.text}",
            err=True,
        )
        raise typer.Exit(1) from None
