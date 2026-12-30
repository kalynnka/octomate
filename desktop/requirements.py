"""Write dependency and schema metadata using the packaged Desktop interpreter."""

import subprocess
import sys
import sysconfig
import tomllib
from collections import defaultdict
from pathlib import Path

from alembic.script import ScriptDirectory
from packaging.requirements import Requirement


def export(*args: str) -> set[str]:
    output = subprocess.check_output(
        [
            "uv",
            "export",
            "--locked",
            "--no-default-groups",
            "--no-emit-workspace",
            "--no-header",
            "--no-annotate",
            *args,
        ],
        text=True,
    )
    lines = output.replace("\\\n", "").splitlines()
    return {
        line
        for line in lines
        if not (marker := Requirement(line.split("--hash=", 1)[0]).marker)
        or marker.evaluate()
    }


def write_requirements(destination: Path) -> None:
    extras = tomllib.loads(Path("pyproject.toml").read_text())["project"][
        "optional-dependencies"
    ]
    base = export()
    owners: dict[str, list[str]] = defaultdict(list)
    for name, dependencies in extras.items():
        if name == "all" or not dependencies:
            continue
        for line in export("--extra", name) - base:
            owners[line].append(name)

    # Extras with overlapping dependencies share one installation of each wheel.
    groups: dict[str, list[str]] = defaultdict(list)
    for line, names in owners.items():
        group = (
            "codex-runtime"
            if line.startswith("openai-codex-cli-bin==")
            else "+".join(names)
        )
        groups[group].append(line)
    destination.mkdir()
    for group, lines in groups.items():
        (destination / f"{group}.txt").write_text("\n".join(sorted(lines)) + "\n")


if __name__ == "__main__":
    app = Path(sys.argv[1])
    write_requirements(app / "requirements")
    packages = Path(sysconfig.get_path("purelib"))
    migrations = packages / "octomate" / "migrations"
    (head,) = ScriptDirectory(migrations).get_heads()
    (app / "schema-head").write_text(head)
