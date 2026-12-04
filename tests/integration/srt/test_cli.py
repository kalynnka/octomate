"""Editable clients need explicit development grants; installed clients do not."""

import json
import sys
from contextlib import suppress
from pathlib import Path

import anyio
import octomate_cli
import octomate_protocol
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate.habitat.srt import SrtHabitat
from tests.agent.claude.test_driven_transcript import (
    FIRST,
    SECOND,
    SECRET,
    a_driven_turn,
    kept_bytes,
    served,
)


async def test_clients_follow_runtime_read_policy(
    habitat: SrtHabitat, tmp_path: Path
) -> None:
    result = await habitat.run(
        [
            "python",
            "-c",
            "import octomate_cli, octomate_protocol; "
            "print(octomate_cli.__file__); print(octomate_protocol.__file__)",
        ],
        workdir=str(tmp_path),
    )
    if any(
        not Path(module.__file__).is_relative_to(sys.prefix)
        for module in (octomate_cli, octomate_protocol)
    ):
        assert result.exit_code != 0
        assert "ModuleNotFoundError" in result.stderr
    else:
        assert result.exit_code == 0, result.stderr
        paths = result.stdout.splitlines()
        assert len(paths) == 2
        assert all(Path(path).is_relative_to(sys.prefix) for path in paths)

    root = Path(await anyio.Path(__file__).resolve()).parents[3]
    for source in (
        root / "cli/octomate_cli/__init__.py",
        root / "protocol/octomate_protocol/__init__.py",
    ):
        assert source.is_file()
        result = await habitat.run(["cat", str(source)], workdir=str(tmp_path))
        assert result.exit_code != 0
        assert not result.stdout


async def test_claude_hook_uploads_from_srt(
    habitat: SrtHabitat, tmp_path: Path, in_memory_engine: AsyncEngine
) -> None:
    await habitat.stop()
    habitat.config = habitat.config.model_copy(
        update={
            "read_paths": [
                Path(module.__file__).parent.parent
                for module in (octomate_cli, octomate_protocol)
            ]
        }
    )
    await habitat.prepare()
    root = Path(await anyio.Path(__file__).resolve()).parents[3]
    result = await habitat.run(
        ["cat", str(root / "octomate/__init__.py")], workdir=str(tmp_path)
    )
    assert result.exit_code != 0
    assert not result.stdout

    path = tmp_path / "session.jsonl"
    async with (
        a_driven_turn() as (_, octomate, conversation, user),
        served(octomate) as base,
    ):
        for event, content in (("Stop", FIRST), ("SessionEnd", FIRST + SECOND)):
            path.write_bytes(content)
            async with habitat.resident(
                "octomate",
                "claude",
                "upload",
                "--conversation",
                str(conversation.id),
                workdir=str(tmp_path),
                env={
                    "OCTOMATE_CLI_URL": base,
                    "OCTOMATE_CLI_TOKEN": SECRET.get_secret_value(),
                },
            ) as stream:
                await stream.send(
                    json.dumps(
                        {
                            "hook_event_name": event,
                            "session_id": str(conversation.id),
                            "transcript_path": str(path),
                        }
                    ).encode()
                )
                await stream.send_eof()
                with suppress(anyio.EndOfStream):
                    assert await stream.receive() == b""
            assert await kept_bytes(octomate, conversation, user) == content
