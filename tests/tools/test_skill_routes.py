from collections.abc import AsyncIterator
from pathlib import Path

import httpx2
import opendal
import pytest
from fastmcp import Skill
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.config import OctomateConfig
from octomate.database import async_session
from octomate.managers.files import FileManager
from octomate.schemas.user import User
from tests.support.skills import github_skill, skill_zip
from tests.support.users import auth_config


@pytest.fixture
def package() -> Skill:
    return Skill(
        name="review",
        description="Review changes.",
        instructions="Read references/check.md.",
        files={
            "references/check.md": "Check ownership.",
            "assets/data.bin": b"\x00\xff",
        },
    )


@pytest.fixture
async def client(
    in_memory_engine: AsyncEngine, tmp_path: Path
) -> AsyncIterator[httpx2.AsyncClient]:
    app = Octomate(
        config=OctomateConfig(auth=auth_config()),
        files=FileManager(
            storage=opendal.AsyncOperator("fs", root=str(tmp_path / "files"))
        ),
    )
    assert app.auth is not None
    password = await app.auth.hash_password(SecretStr("correct horse battery staple"))
    async with async_session() as session:
        session.add(User(username="alice", password_hash=password))
        session.add(User(username="bob", password_hash=password))
        await session.commit()
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url="http://octomate",
        headers={"X-Octomate-Request": "1"},
    ) as client:
        response = await client.post(
            "/api/auth/login",
            json={"username": "alice", "password": "correct horse battery staple"},
        )
        assert response.status_code == 204
        yield client


@pytest.mark.parametrize("source", ["github", "vercel", "upload"])
async def test_human_installs_and_inspects_only_their_own_skills(
    client: httpx2.AsyncClient,
    package: Skill,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
) -> None:
    github_skill(monkeypatch, package)
    if source == "vercel":
        response = await client.post(
            "/api/skills",
            json={
                "source": "vercel",
                "command": "npx skills add example/skills --skill review",
            },
        )
    elif source == "github":
        response = await client.post(
            "/api/skills",
            json={
                "source": "github",
                "url": "https://github.com/example/skills/tree/main/skills/review",
            },
        )
    else:
        response = await client.post(
            "/api/skills/upload",
            files={
                "package": (
                    "review.zip",
                    skill_zip(package, "review/"),
                    "application/zip",
                )
            },
        )
    assert response.status_code == 201, response.text
    skill_id = response.json()["id"]
    listing = await client.get("/api/skills")
    assert listing.status_code == 200
    assert listing.headers["cache-control"] == "no-store"
    assert listing.json() == [response.json()]
    assert set(response.json()) == {"id", "manifest", "created_at"}
    for path, data in package.files.items():
        read = await client.get(f"/api/skills/{skill_id}/files/{path}")
        assert read.status_code == 200
        assert read.content == data
        assert read.headers["content-disposition"] == "attachment"
        assert read.headers["x-content-type-options"] == "nosniff"
    await client.post(
        "/api/auth/login",
        json={"username": "bob", "password": "correct horse battery staple"},
    )
    assert (await client.get("/api/skills")).json() == []
    assert (
        await client.get(f"/api/skills/{skill_id}/files/SKILL.md")
    ).status_code == 404


async def test_browser_auth_csrf_and_standard_package_validation(
    client: httpx2.AsyncClient,
    package: Skill,
) -> None:
    response = await client.post(
        "/api/skills", json={"source": "github", "url": "https://localhost/secret"}
    )
    assert response.status_code == 422
    response = await client.post(
        "/api/skills/upload", files={"package": ("plugin.zip", b"not a ZIP")}
    )
    assert response.status_code == 400
    assert (await client.get("/api/skills")).json() == []
    client.headers.pop("X-Octomate-Request")
    assert (
        await client.post(
            "/api/skills/upload", files={"package": ("review.zip", skill_zip(package))}
        )
    ).status_code == 403
    client.cookies.clear()
    assert (await client.get("/api/skills")).status_code == 401


async def test_delete_requires_owner_and_browser_protection(
    client: httpx2.AsyncClient, package: Skill
) -> None:
    response = await client.post(
        "/api/skills/upload",
        files={"package": ("review.zip", skill_zip(package))},
    )
    assert response.status_code == 201
    url = f"/api/skills/{response.json()['id']}"
    await client.post(
        "/api/auth/login",
        json={"username": "bob", "password": "correct horse battery staple"},
    )
    assert (await client.delete(url)).status_code == 404
    await client.post(
        "/api/auth/login",
        json={"username": "alice", "password": "correct horse battery staple"},
    )
    client.headers.pop("X-Octomate-Request")
    assert (await client.delete(url)).status_code == 403
    client.headers["X-Octomate-Request"] = "1"
    assert (await client.get(f"{url}/files/SKILL.md")).status_code == 200
    assert (await client.delete(url)).status_code == 204
    assert (await client.get("/api/skills")).json() == []
    assert (await client.get(f"{url}/files/SKILL.md")).status_code == 404
    assert (await client.delete(url)).status_code == 404
    client.cookies.clear()
    assert (await client.delete(url)).status_code == 401
