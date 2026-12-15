"""Editable clients need explicit development grants; installed clients do not."""

import sys
from pathlib import Path

import anyio
import octomate_cli
import octomate_protocol

from octomate.habitat.srt import SrtHabitat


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
