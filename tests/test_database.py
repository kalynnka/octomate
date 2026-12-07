from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from threading import Event

import aiosqlite
import anyio
import pytest
from pydantic import ValidationError
from sqlalchemy import DateTime, literal, select
from sqlalchemy.exc import StatementError
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import StaticPool
from uuid_utils.compat import uuid7

from octomate.config.base import OCTOMATE_HOME_ENV
from octomate.config.database import DEFAULT_DB_URL, DatabaseSettings
from octomate.database import async_session
from octomate.models import Base
from octomate.models.base import UTCDateTime
from octomate.schemas.spills import ToolOutputSpill


def test_every_datetime_column_uses_the_aware_mapping() -> None:
    for table in Base.metadata.tables.values():
        for column in table.c:
            assert not isinstance(column.type, DateTime), str(column)
            if isinstance(column.type, UTCDateTime):
                assert isinstance(column.type.impl, DateTime)
                assert column.type.impl.timezone


@pytest.mark.parametrize(
    "offset", [timedelta(hours=5, minutes=30), timedelta(hours=-4)]
)
async def test_datetime_round_trip_preserves_the_instant_in_utc(
    in_memory_engine: AsyncEngine, offset: timedelta
) -> None:
    instant = datetime(2026, 9, 7, 1, 2, 3, tzinfo=timezone(offset))
    spill = ToolOutputSpill(handle="offset", payload=b"fixture", created_at=instant)
    async with async_session() as session:
        session.add(spill)
        await session.commit()
    async with async_session() as session:
        stored = await session.one_or_none(
            ToolOutputSpill,
            expressions=[ToolOutputSpill["created_at"] == instant],
        )
    assert stored is not None
    assert stored.created_at == instant
    assert stored.created_at.tzinfo is UTC
    assert stored.model_dump(mode="json")["created_at"] == (
        instant.astimezone(UTC).isoformat().replace("+00:00", "Z")
    )


async def test_naive_datetimes_are_rejected_by_schema_and_orm(
    in_memory_engine: AsyncEngine,
) -> None:
    naive = datetime(2026, 9, 7, 1, 2, 3)
    with pytest.raises(ValidationError, match="timezone"):
        ToolOutputSpill(handle="naive", payload=b"fixture", created_at=naive)
    async with in_memory_engine.connect() as connection:
        with pytest.raises(StatementError, match="Datetime must include a timezone"):
            await connection.execute(select(literal(naive, type_=UTCDateTime())))


async def test_legacy_sqlite_datetimes_are_read_as_utc(
    in_memory_engine: AsyncEngine,
) -> None:
    identifier = uuid7()
    async with in_memory_engine.begin() as connection:
        await connection.exec_driver_sql(
            "INSERT INTO tool_output_spills (id, handle, payload, created_at) "
            "VALUES (?, ?, ?, ?)",
            (identifier.hex, "legacy", b"fixture", "2026-09-07 01:02:03.000000"),
        )
    async with async_session() as session:
        stored = await session.get(ToolOutputSpill, identifier)
    assert stored is not None
    assert stored.created_at == datetime(2026, 9, 7, 1, 2, 3, tzinfo=UTC)


def test_db_url_defaults_when_config_is_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(OCTOMATE_HOME_ENV, str(tmp_path))
    monkeypatch.delenv("OCTOMATE_DB_URL", raising=False)
    assert DatabaseSettings().db_url == DEFAULT_DB_URL


def test_db_url_env_beats_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "octomate.yaml").write_text(
        "db_url: sqlite+aiosqlite:///from-yaml.db\n"
    )
    monkeypatch.setenv(OCTOMATE_HOME_ENV, str(tmp_path))
    monkeypatch.setenv("OCTOMATE_DB_URL", "sqlite+aiosqlite:///from-env.db")
    assert DatabaseSettings().db_url == "sqlite+aiosqlite:///from-env.db"

    monkeypatch.delenv("OCTOMATE_DB_URL")
    assert DatabaseSettings().db_url == "sqlite+aiosqlite:///from-yaml.db"


async def test_concurrent_sessions_get_their_own_connections(
    in_memory_engine: AsyncEngine,
) -> None:
    """Every concurrency test in the suite rests on this.

    An in-memory SQLite is pooled with `StaticPool` — a second connection would
    open a second, empty database, so the whole process shares one. Four
    coroutines then queue on it and no race can be reproduced, which means a test
    written against that pool passes whether or not the code beneath it is
    correct. Production pools a file URL with `AsyncAdaptedQueuePool`; the fixture
    has to do the same or it is testing a machine nobody runs.
    """
    assert not isinstance(in_memory_engine.pool, StaticPool)

    connections: list[int] = []

    async def touch() -> None:
        async with async_session() as session:
            bound = (await session.connection()).sync_connection
            assert bound is not None
            connections.append(id(bound.connection.dbapi_connection))
            # Held open, so the four overlap rather than recycling one connection.
            await anyio.sleep(0.05)

    async with anyio.create_task_group() as tasks:
        for _ in range(4):
            tasks.start_soon(touch)

    assert len(set(connections)) == 4


async def test_sqlite_stop_during_close_finishes(
    in_memory_engine: AsyncEngine,
) -> None:
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = Event()

    def hold() -> int:
        loop.call_soon_threadsafe(started.set)
        if not release.wait(5):
            raise TimeoutError("SQLite worker was not released")
        return 1

    async with in_memory_engine.connect() as connection:
        raw = await connection.get_raw_connection()
        driver = raw.driver_connection
        assert isinstance(driver, aiosqlite.Connection)
        await driver.create_function("hold", 0, hold)
        busy = asyncio.ensure_future(driver.execute("SELECT hold()"))
        try:
            await asyncio.wait_for(started.wait(), 5)
            closing = asyncio.create_task(driver.close())
            await asyncio.sleep(0)
            stopped = driver.stop()
            release.set()
            await busy
            await asyncio.wait_for(closing, 5)
            if stopped is not None:
                await asyncio.wait_for(stopped, 5)
        finally:
            release.set()
            await busy
            await connection.invalidate()


@pytest.mark.parametrize("iteration", [0, 1])
async def test_database_fixture_isolates_rows_and_schema(
    in_memory_engine: AsyncEngine, iteration: int
) -> None:
    async with async_session() as session:
        assert await session.list(ToolOutputSpill) == []
        session.add(ToolOutputSpill(handle="isolation", payload=bytes([iteration])))
        await session.commit()
    async with in_memory_engine.begin() as connection:
        indexed = await connection.exec_driver_sql(
            "SELECT count(*) FROM thread_messages_fts"
        )
        assert indexed.scalar_one() == 0
        await connection.exec_driver_sql("DROP TABLE thread_messages_fts")
