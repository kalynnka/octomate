"""Standard skill packages served without contacting GitHub."""

import hashlib
from io import BytesIO
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest
from fastmcp import Skill

from octomate.skills.fetch import GitFetchState, GitSkillFetcher, SkillFetcher


def skill_zip(skill: Skill, prefix: str = "") -> bytes:
    contents = BytesIO()
    with ZipFile(contents, "w") as archive:
        for path, data in skill.files.items():
            archive.writestr(prefix + path, data)
    return contents.getvalue()


def github_skill(
    monkeypatch: pytest.MonkeyPatch,
    skill: Skill,
    *,
    mode: str = "100644",
    directory: str | None = None,
    other_skills: dict[str, Skill] | None = None,
) -> list[str]:
    reads: list[str] = []
    prefix = f"{directory}/" if directory is not None else f"skills/{skill.name}/"
    contents = {prefix + path: data for path, data in skill.files.items()}
    for folder, other in (other_skills or {}).items():
        contents.update(
            {f"{folder}/{path}": data for path, data in other.files.items()}
        )
    contents["unrelated.txt"] = b"Unrelated repository file"
    blobs = {
        hashlib.sha256(path.encode()).hexdigest()[:40]: (path, data)
        for path, data in contents.items()
    }

    async def run(
        self: GitSkillFetcher,
        state: GitFetchState,
        args: list[str],
        data: bytes = b"",
        limit: int = 17 * 1024 * 1024,
    ) -> bytes:
        if args[0] == "init":
            return b""
        if args[1] == "fetch":
            assert args[-2] == "https://github.com/example/skills.git"
            assert args[-1] in {"HEAD", "main"}
            return b""
        if args[1] == "ls-tree":
            assert args[-1] == "FETCH_HEAD"
            return b"".join(
                f"{mode} blob {oid} {len(content)}\t{path}\0".encode()
                for oid, (path, content) in blobs.items()
            )
        assert args[1:] == ["cat-file", "--batch"]
        output = bytearray()
        for oid in data.decode().splitlines():
            path, content = blobs[oid]
            reads.append(path)
            output.extend(f"{oid} blob {len(content)}\n".encode() + content + b"\n")
        return bytes(output)

    monkeypatch.setattr(GitSkillFetcher, "run", run)
    monkeypatch.setattr(
        SkillFetcher,
        "fetch_repository_description",
        AsyncMock(return_value="Skills for reviewing and shipping code."),
    )
    return reads
