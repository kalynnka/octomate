"""Standard skill packages served without contacting GitHub."""

from io import BytesIO
from zipfile import ZipFile

import httpx2
import pytest
from fastmcp import Skill

from octomate.managers.skills import GitHubTreeEntry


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
    truncated: bool = False,
) -> list[httpx2.Request]:
    requests: list[httpx2.Request] = []
    sha = "a" * 40
    prefix = f"skills/{skill.name}/"
    entries: list[GitHubTreeEntry] = [
        {"path": prefix + path, "mode": mode, "type": "blob"} for path in skill.files
    ]
    entries.append({"path": "unrelated.txt", "mode": "100644", "type": "blob"})

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        if request.url.host == "api.github.com":
            if request.url.path.endswith("/commits/main"):
                return httpx2.Response(200, json={"sha": sha})
            assert request.url.path.endswith(f"/git/trees/{sha}")
            assert request.url.params["recursive"] == "1"
            return httpx2.Response(200, json={"tree": entries, "truncated": truncated})
        assert request.url.host == "raw.githubusercontent.com"
        expected = f"/example/skills/{sha}/{prefix}"
        assert request.url.path.startswith(expected)
        return httpx2.Response(
            200, content=skill.files[request.url.path.removeprefix(expected)]
        )

    monkeypatch.setattr(
        "octomate.managers.skills.PublicMcpTransport",
        lambda: httpx2.MockTransport(respond),
    )
    return requests
