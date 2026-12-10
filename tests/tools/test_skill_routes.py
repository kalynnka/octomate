from collections.abc import AsyncIterator
from pathlib import Path

import httpx2
import opendal
import pytest
from fastmcp import Skill
from pydantic import UUID7, SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.config import OctomateConfig
from octomate.database import async_session
from octomate.managers.files import FileManager
from octomate.managers.skills import SkillManager
from octomate.schemas.skills import (
    ArchiveSkillSource,
    SkillInstallRequest,
    SkillPack,
)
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
    installed = response.json()
    [member] = installed["skills"]
    skill_id = member["id"]
    listing = await client.get("/api/skills")
    assert listing.status_code == 200
    assert listing.headers["cache-control"] == "no-store"
    assert listing.json() == installed["skills"]
    packs = await client.get("/api/skills/packs")
    assert packs.status_code == 200
    assert packs.headers["cache-control"] == "no-store"
    assert packs.json() == [installed]
    assert set(installed) == {
        "id",
        "name",
        "description",
        "source",
        "created_at",
        "skills",
    }
    assert set(member) == {"id", "pack_id", "manifest", "created_at"}
    assert member["pack_id"] == installed["id"]
    async with async_session() as session:
        [pack] = await session.list(SkillPack)
        assert str(pack.id) == installed["id"]
        assert pack.source is not None
        assert pack.source.source == source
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
    assert (await client.get("/api/skills/packs")).json() == []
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
    assert (await client.get("/api/skills/packs")).status_code == 401


async def test_vercel_repository_command_installs_a_pack(
    client: httpx2.AsyncClient, package: Skill, monkeypatch: pytest.MonkeyPatch
) -> None:
    second = Skill(name="ship", description="Ship code.", instructions="Ship.")
    github_skill(monkeypatch, package, other_skills={"skills/ship": second})
    response = await client.post(
        "/api/skills",
        json={"source": "vercel", "command": "npx skills@latest add example/skills"},
    )
    assert response.status_code == 201, response.text
    pack = response.json()
    assert pack["name"] == "example/skills"
    assert pack["description"] == "Skills for reviewing and shipping code."
    assert [member["manifest"] for member in pack["skills"]] == [
        package.manifest.model_dump(mode="json"),
        second.manifest.model_dump(mode="json"),
    ]
    assert (await client.get("/api/skills")).json() == pack["skills"]
    assert (await client.get("/api/skills/packs")).json() == [pack]
    removed, retained = pack["skills"]
    assert (await client.delete(f"/api/skills/{removed['id']}")).status_code == 204
    pack["skills"] = [retained]
    assert (await client.get("/api/skills/packs")).json() == [pack]
    assert (await client.delete(f"/api/skills/{retained['id']}")).status_code == 204
    assert (await client.get("/api/skills/packs")).json() == []


async def test_delete_pack_removes_only_the_owners_members(
    client: httpx2.AsyncClient, package: Skill, monkeypatch: pytest.MonkeyPatch
) -> None:
    second = Skill(name="ship", description="Ship code.", instructions="Ship.")
    github_skill(monkeypatch, package, other_skills={"skills/ship": second})
    response = await client.post(
        "/api/skills",
        json={"source": "vercel", "command": "npx skills add example/skills"},
    )
    assert response.status_code == 201
    pack = response.json()
    path = f"/api/skills/packs/{pack['id']}"
    client.headers.pop("X-Octomate-Request")
    assert (await client.delete(path)).status_code == 403
    client.headers["X-Octomate-Request"] = "1"
    await client.post(
        "/api/auth/login",
        json={"username": "bob", "password": "correct horse battery staple"},
    )
    assert (await client.delete(path)).status_code == 404
    await client.post(
        "/api/auth/login",
        json={"username": "alice", "password": "correct horse battery staple"},
    )
    assert (await client.get("/api/skills/packs")).json() == [pack]
    assert (await client.delete(path)).status_code == 204
    assert (await client.get("/api/skills/packs")).json() == []
    assert (await client.get("/api/skills")).json() == []
    for member in pack["skills"]:
        assert (
            await client.get(f"/api/skills/{member['id']}/files/SKILL.md")
        ).status_code == 404
    assert (await client.delete(path)).status_code == 404


@pytest.mark.parametrize("upload", [False, True])
async def test_install_response_contains_every_pack_member(
    client: httpx2.AsyncClient,
    package: Skill,
    monkeypatch: pytest.MonkeyPatch,
    upload: bool,
) -> None:
    second = Skill(name="ship", description="Ship code.", instructions="Ship.")

    async def install(
        manager: SkillManager, owner_id: UUID7, source: SkillInstallRequest | bytes
    ) -> SkillPack:
        return await manager.install_pack(
            owner_id,
            "Engineering",
            [package, second],
            source=ArchiveSkillSource() if isinstance(source, bytes) else source,
        )

    monkeypatch.setattr(
        SkillManager, "install_archive" if upload else "install_from_github", install
    )
    response = (
        await client.post(
            "/api/skills/upload", files={"package": ("pack.zip", b"fixture")}
        )
        if upload
        else await client.post(
            "/api/skills",
            json={"source": "github", "url": "https://github.com/example/skills"},
        )
    )
    assert response.status_code == 201, response.text
    pack = response.json()
    assert set(pack) == {"id", "name", "description", "source", "created_at", "skills"}
    assert pack["name"] == "Engineering"
    assert [skill["manifest"] for skill in pack["skills"]] == [
        package.manifest.model_dump(mode="json"),
        second.manifest.model_dump(mode="json"),
    ]
    assert all(skill["pack_id"] == pack["id"] for skill in pack["skills"])
    assert (await client.get("/api/skills")).json() == pack["skills"]
    for member, expected in zip(pack["skills"], [package, second], strict=True):
        assert set(member) == {"id", "pack_id", "manifest", "created_at"}
        read = await client.get(f"/api/skills/{member['id']}/files/SKILL.md")
        assert read.content == expected.files["SKILL.md"]


async def test_delete_requires_owner_and_browser_protection(
    client: httpx2.AsyncClient, package: Skill
) -> None:
    response = await client.post(
        "/api/skills/upload",
        files={"package": ("review.zip", skill_zip(package))},
    )
    assert response.status_code == 201
    [member] = response.json()["skills"]
    url = f"/api/skills/{member['id']}"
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
