from datetime import UTC, datetime, timedelta
from typing import Literal

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.orm.exc import StaleDataError

from octomate.database import async_session
from octomate.schemas.mcp import NoAuthMcp
from octomate.schemas.mcp_catalog import (
    McpCatalog,
    McpCatalogRefreshFailure,
    McpCatalogRefreshSuccess,
    McpCatalogSnapshot,
)
from tests.support.users import a_user


@pytest.fixture(autouse=True)
async def db(in_memory_engine: AsyncEngine) -> None:
    return


@pytest.fixture
async def installation() -> NoAuthMcp:
    owner = await a_user()
    instance = NoAuthMcp(
        user_id=owner.id,
        name="Research",
        namespace="research",
        url="https://mcp.example/mcp",
    )
    async with async_session() as session:
        session.add(instance)
        await session.commit()
    return instance


async def test_complete_catalog_survives_a_new_session(installation: NoAuthMcp) -> None:
    now = datetime.now(UTC)
    snapshot = McpCatalogSnapshot.model_validate(
        {
            "refreshed_at": now,
            "instructions": "Search the user's authorized workspace.",
            "tools": [
                {
                    "name": f"search_{index}",
                    "title": f"Search {index}",
                    "description": "Search documents",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                    },
                    "outputSchema": {"type": "object"},
                    "annotations": {"readOnlyHint": True},
                    "_meta": {"ui": {"resourceUri": "ui://research/search.html"}},
                    "providerExtension": {"index": index},
                }
                for index in range(290)
            ],
            "resources": [
                {
                    "uri": "ui://research/search.html",
                    "name": "Search app",
                    "mimeType": "text/html;profile=mcp-app",
                    "_meta": {"ui": {"prefersBorder": True}},
                }
            ],
        }
    )
    catalog = McpCatalog(
        mcp_id=installation.id,
        mode="auto",
        supports_mcp_apps=True,
        context_key="authorized-installation",
        snapshot=snapshot,
        last_refresh=McpCatalogRefreshSuccess(attempted_at=now, completed_at=now),
    )
    async with async_session() as session:
        session.add(catalog)
        await session.commit()

    async with async_session() as session:
        loaded = await session.get(McpCatalog, catalog.id)
        assert loaded is not None
        assert loaded.snapshot is not None
        assert loaded.snapshot.model_dump(mode="json", by_alias=True) == (
            snapshot.model_dump(mode="json", by_alias=True)
        )
        assert len(loaded.snapshot.tools_by_name) == 290
        assert loaded.last_refresh == catalog.last_refresh
        assert loaded.version == 1


async def test_failure_preserves_empty_successful_snapshot(
    installation: NoAuthMcp,
) -> None:
    catalog = McpCatalog(
        mcp_id=installation.id,
        mode="legacy",
        supports_mcp_apps=False,
        context_key="public-installation",
    )
    async with async_session() as session:
        session.add(catalog)
        await session.commit()

    now = datetime.now(UTC)
    async with async_session() as session:
        loaded = await session.get(McpCatalog, catalog.id)
        assert loaded is not None
        assert loaded.snapshot is None
        assert loaded.last_refresh is None
        loaded.last_refresh = McpCatalogRefreshFailure(
            attempted_at=now, completed_at=now, error="Upstream timed out"
        )
        await session.commit()

    snapshot = McpCatalogSnapshot(
        refreshed_at=now, instructions="", tools=[], resources=[]
    )
    async with async_session() as session:
        loaded = await session.get(McpCatalog, catalog.id)
        assert loaded is not None
        assert loaded.snapshot is None
        assert isinstance(loaded.last_refresh, McpCatalogRefreshFailure)
        loaded.snapshot = snapshot
        loaded.last_refresh = McpCatalogRefreshSuccess(
            attempted_at=now, completed_at=now
        )
        await session.commit()

    async with async_session() as session:
        loaded = await session.get(McpCatalog, catalog.id)
        assert loaded is not None
        loaded.last_refresh = McpCatalogRefreshFailure(
            attempted_at=now + timedelta(seconds=1),
            completed_at=now + timedelta(seconds=2),
            error="Upstream timed out again",
        )
        await session.commit()

    async with async_session() as session:
        loaded = await session.get(McpCatalog, catalog.id)
        assert loaded is not None
        assert loaded.snapshot == snapshot
        assert isinstance(loaded.last_refresh, McpCatalogRefreshFailure)
        assert loaded.last_refresh.error == "Upstream timed out again"
        assert loaded.version == 4


async def test_profiles_and_installations_remain_separate(
    installation: NoAuthMcp,
) -> None:
    other_owner = await a_user("other")
    other = NoAuthMcp(
        user_id=other_owner.id,
        name=installation.name,
        namespace=installation.namespace,
        url=installation.url,
    )
    modes: list[Literal["auto", "legacy"]] = ["auto", "legacy"]
    catalogs = [
        McpCatalog(
            mcp_id=instance.id,
            mode=mode,
            supports_mcp_apps=apps,
            context_key=str(instance.id),
        )
        for instance in (installation, other)
        for mode in modes
        for apps in (True, False)
    ]
    async with async_session() as session:
        session.add(other)
        await session.flush()
        for catalog in catalogs:
            session.add(catalog)
        await session.commit()

    async with async_session() as session:
        session.add(
            McpCatalog(
                mcp_id=installation.id,
                mode="auto",
                supports_mcp_apps=True,
                context_key="different-context-does-not-create-another-profile",
            )
        )
        with pytest.raises(IntegrityError, match="UNIQUE constraint failed"):
            await session.commit()

    async with async_session() as session:
        instance = await session.get(NoAuthMcp, installation.id)
        assert instance is not None
        await session.delete(instance)
        await session.commit()

    async with async_session() as session:
        for catalog in catalogs:
            loaded = await session.get(McpCatalog, catalog.id)
            assert (loaded is None) == (catalog.mcp_id == installation.id)


async def test_stale_publication_cannot_overwrite_newer_state(
    installation: NoAuthMcp,
) -> None:
    catalog = McpCatalog(
        mcp_id=installation.id,
        mode="auto",
        supports_mcp_apps=False,
        context_key="public-installation",
    )
    async with async_session() as session:
        session.add(catalog)
        await session.commit()

    now = datetime.now(UTC)
    snapshot = McpCatalogSnapshot(
        refreshed_at=now, instructions="New catalog", tools=[], resources=[]
    )
    async with async_session() as first, async_session() as second:
        stale = await first.get(McpCatalog, catalog.id)
        current = await second.get(McpCatalog, catalog.id)
        assert stale is not None
        assert current is not None
        current.snapshot = snapshot
        await second.commit()
        stale.last_refresh = McpCatalogRefreshFailure(
            attempted_at=now, completed_at=now, error="An older refresh failed"
        )
        with pytest.raises(StaleDataError):
            await first.commit()

    async with async_session() as session:
        loaded = await session.get(McpCatalog, catalog.id)
        assert loaded is not None
        assert loaded.snapshot == snapshot
        assert loaded.last_refresh is None
        assert loaded.version == 2
