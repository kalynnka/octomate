"""Backfill pack membership on copies without changing installed skill resources."""

import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest
from alembic import command
from alembic.config import Config
from fastmcp import Skill
from octomate_cli import deployment
from sqlalchemy.engine import make_url
from uuid_utils.compat import uuid7

from octomate.config.database import database_settings
from octomate.schemas.skills import (
    GitHubSkillSource,
    SkillInstallRequest,
    VercelSkillSource,
)


@pytest.mark.parametrize(
    ("source", "name", "expected"),
    [
        (
            GitHubSkillSource.model_validate(
                {"source": "github", "url": "https://github.com/example/skills"}
            ),
            "skills",
            "example/skills",
        ),
        (
            VercelSkillSource(
                source="vercel", command="npx skills@latest add example/skills"
            ),
            "skills",
            "example/skills",
        ),
        (
            VercelSkillSource(source="vercel", command="npx skills add example/skills"),
            "Curated",
            "Curated",
        ),
    ],
)
def test_pack_metadata_migration_preserves_members_and_custom_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: SkillInstallRequest,
    name: str,
    expected: str,
) -> None:
    config = Config(str(deployment.ALEMBIC_INI))
    original = tmp_path / "before.sqlite3"
    original_url = f"sqlite+aiosqlite:///{original}"
    monkeypatch.setenv("OCTOMATE_DB_URL", original_url)
    monkeypatch.setattr(database_settings, "db_url", original_url)
    monkeypatch.setattr("logging.config.fileConfig", Mock())
    assert Path(make_url(database_settings.db_url).database or "").resolve() == original
    command.upgrade(config, "913c9a6f0c8f")
    owner_id, pack_id = uuid7().hex, uuid7().hex
    skill_ids = [uuid7().hex, uuid7().hex]
    authored = Skill(name="review", description="Review code.", instructions="Review.")
    timestamp = "2026-12-01 10:00:00.000000"
    with closing(sqlite3.connect(original)) as connection, connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(
            "INSERT INTO users (id, username, name) VALUES (?, ?, ?)",
            (owner_id, "owner", "Owner"),
        )
        connection.execute(
            "INSERT INTO skill_packs (id, owner_id, name, source, created_at) VALUES (?, ?, ?, ?, ?)",
            (pack_id, owner_id, name, source.model_dump_json(), timestamp),
        )
        for skill_id in skill_ids:
            connection.execute(
                "INSERT INTO skills (id, pack_id, owner_id, manifest, created_at) VALUES (?, ?, ?, ?, ?)",
                (
                    skill_id,
                    pack_id,
                    owner_id,
                    authored.manifest.model_dump_json(),
                    timestamp,
                ),
            )
    migrated = tmp_path / "copy.sqlite3"
    with (
        closing(sqlite3.connect(f"file:{original}?mode=ro", uri=True)) as original_db,
        closing(sqlite3.connect(migrated)) as copy_db,
    ):
        original_db.backup(copy_db)
    migrated_url = f"sqlite+aiosqlite:///{migrated}"
    monkeypatch.setenv("OCTOMATE_DB_URL", migrated_url)
    monkeypatch.setattr(database_settings, "db_url", migrated_url)
    assert Path(make_url(database_settings.db_url).database or "").resolve() == migrated
    command.upgrade(config, "head")
    command.check(config)
    with closing(sqlite3.connect(migrated)) as connection:
        assert connection.execute(
            "SELECT name, description FROM skill_packs"
        ).fetchall() == [(expected, None)]
        assert connection.execute(
            "SELECT id, pack_id FROM skills ORDER BY id"
        ).fetchall() == [(skill_id, pack_id) for skill_id in skill_ids]
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    assert deployment.revisions(original) == ("913c9a6f0c8f",)
    command.downgrade(config, "913c9a6f0c8f")
    with closing(sqlite3.connect(migrated)) as connection:
        assert connection.execute(
            "SELECT id, pack_id FROM skills ORDER BY id"
        ).fetchall() == [(skill_id, pack_id) for skill_id in skill_ids]


@pytest.mark.parametrize("count", [0, 2])
def test_pack_migration_preserves_owned_skill_and_file_identities(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    config = Config(str(deployment.ALEMBIC_INI))
    original = tmp_path / "before.sqlite3"
    original_url = f"sqlite+aiosqlite:///{original}"
    monkeypatch.setenv("OCTOMATE_DB_URL", original_url)
    monkeypatch.setattr(database_settings, "db_url", original_url)
    monkeypatch.setattr("logging.config.fileConfig", Mock())
    assert Path(make_url(database_settings.db_url).database or "").resolve() == original
    command.upgrade(config, "f4f214b262bb")

    authored = Skill(name="review", description="Review code.", instructions="Review.")
    timestamp = "2026-12-01 10:00:00.000000"
    with closing(sqlite3.connect(original)) as connection, connection:
        connection.execute("PRAGMA foreign_keys=ON")
        for index in range(count):
            owner_id, skill_id, file_id = (uuid7().hex for _ in range(3))
            connection.execute(
                "INSERT INTO users (id, username, name) VALUES (?, ?, ?)",
                (owner_id, f"owner-{index}", f"Owner {index}"),
            )
            connection.execute(
                "INSERT INTO skills (id, owner_id, manifest, created_at) VALUES (?, ?, ?, ?)",
                (skill_id, owner_id, authored.manifest.model_dump_json(), timestamp),
            )
            connection.execute(
                "INSERT INTO files (id, owner_id, name, media_type, size, provider, key, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    file_id,
                    owner_id,
                    "SKILL.md",
                    "text/markdown",
                    len(authored.files["SKILL.md"]),
                    "fs",
                    file_id,
                    timestamp,
                ),
            )
            connection.execute(
                "INSERT INTO skill_files (skill_id, path, file_id) VALUES (?, ?, ?)",
                (skill_id, "SKILL.md", file_id),
            )
        skills_before = connection.execute(
            "SELECT id, owner_id, manifest, created_at FROM skills ORDER BY id"
        ).fetchall()
        files_before = connection.execute(
            "SELECT id, owner_id, name, media_type, size, provider, key, created_at "
            "FROM files ORDER BY id"
        ).fetchall()
        links_before = connection.execute(
            "SELECT * FROM skill_files ORDER BY skill_id, path"
        ).fetchall()

    migrated = tmp_path / "copy.sqlite3"
    with (
        closing(sqlite3.connect(f"file:{original}?mode=ro", uri=True)) as source,
        closing(sqlite3.connect(migrated)) as target,
    ):
        source.backup(target)
    migrated_url = f"sqlite+aiosqlite:///{migrated}"
    monkeypatch.setenv("OCTOMATE_DB_URL", migrated_url)
    monkeypatch.setattr(database_settings, "db_url", migrated_url)
    assert Path(make_url(database_settings.db_url).database or "").resolve() == migrated
    command.upgrade(config, "head")
    command.check(config)

    with closing(sqlite3.connect(migrated)) as connection:
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert (
            connection.execute(
                "SELECT id, owner_id, manifest, created_at FROM skills ORDER BY id"
            ).fetchall()
            == skills_before
        )
        assert connection.execute(
            "SELECT id, owner_id, name, media_type, size, provider, key, created_at, "
            "thumbnail_id FROM files ORDER BY id"
        ).fetchall() == [(*row, None) for row in files_before]
        assert (
            connection.execute(
                "SELECT * FROM skill_files ORDER BY skill_id, path"
            ).fetchall()
            == links_before
        )
        assert connection.execute(
            "SELECT id, owner_id, name, source, created_at FROM skill_packs ORDER BY id"
        ).fetchall() == [
            (skill_id, owner_id, "review", None, created_at)
            for skill_id, owner_id, _, created_at in skills_before
        ]
        assert connection.execute(
            "SELECT id, pack_id FROM skills ORDER BY id"
        ).fetchall() == [(skill_id, skill_id) for skill_id, *_ in skills_before]
        assert (
            next(
                row[3]
                for row in connection.execute("PRAGMA table_info(skills)")
                if row[1] == "pack_id"
            )
            == 1
        )

    assert deployment.revisions(original) == ("f4f214b262bb",)
    command.downgrade(config, "f4f214b262bb")
    with closing(sqlite3.connect(migrated)) as connection:
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert (
            connection.execute(
                "SELECT id, owner_id, manifest, created_at FROM skills ORDER BY id"
            ).fetchall()
            == skills_before
        )
        assert (
            connection.execute(
                "SELECT * FROM skill_files ORDER BY skill_id, path"
            ).fetchall()
            == links_before
        )
