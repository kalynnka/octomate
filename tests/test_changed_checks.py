"""Changed-file CI checks use the project interpreter and propagate failures."""

import runpy
import subprocess
import sys
from pathlib import Path

import pytest

CHECKS = Path(__file__).resolve().parents[1] / ".github/checks/changed.py"


@pytest.mark.parametrize("selected", ["changed.py", "notes.md", "removed.py"])
def test_changed_checks_select_python_and_run_ruff_and_ty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, selected: str
) -> None:
    (tmp_path / "changed.py").write_text("value = 1\n")
    (tmp_path / "notes.md").write_text("notes\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", [str(CHECKS), "base-ref"])
    commands: list[list[str]] = []

    def changed_paths(command: list[str]) -> bytes:
        assert command == [
            "git",
            "diff",
            "--name-only",
            "--diff-filter=ACMR",
            "-z",
            "base-ref",
            "HEAD",
        ]
        return selected.encode() + b"\0"

    def run(command: list[str], *, check: bool) -> subprocess.CompletedProcess[bytes]:
        assert check
        commands.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "check_output", changed_paths)
    monkeypatch.setattr(subprocess, "run", run)
    runpy.run_path(str(CHECKS), run_name="__main__")

    assert commands == (
        [
            ["uvx", "ruff==0.16.4", "check", "changed.py"],
            ["uvx", "ruff==0.16.4", "format", "--check", "changed.py"],
            ["uvx", "ty==1.0.0", "check", "--python", sys.executable, "changed.py"],
        ]
        if selected == "changed.py"
        else []
    )


def test_type_check_failure_fails_the_pipeline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "changed.py").write_text("value: int = 'wrong'\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", [str(CHECKS), "base-ref"])

    def changed_paths(command: list[str]) -> bytes:
        return b"changed.py\0"

    def run(command: list[str], *, check: bool) -> subprocess.CompletedProcess[bytes]:
        assert check
        if command[1] == "ty==1.0.0":
            raise subprocess.CalledProcessError(1, command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "check_output", changed_paths)
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        runpy.run_path(str(CHECKS), run_name="__main__")
