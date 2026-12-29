"""The commissioned-child lifecycle matrix against disposable real microVMs."""

import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.config import OctomateConfig
from octomate.config.habitat import SbxHabitatConfig
from octomate.habitat.sbx import SbxHabitat
from tests.habitat.test_child_lifecycle import (
    test_child_lifecycle_preserves_peer_and_parentage as test_child_lifecycle_preserves_peer_and_parentage,
)
from tests.integration.sbx import remove_sandbox


@pytest.fixture
def commission_timeout() -> float:
    # Real VM preparation is included in the commission's deadline.
    return 30


@pytest.fixture
def commission_config() -> SbxHabitatConfig:
    image = os.environ.get("SBX_TEST_IMAGE")
    if not image:
        pytest.fail("Set SBX_TEST_IMAGE to the immutable SDK image reference")
    return SbxHabitatConfig(image=image)


@pytest.fixture
async def host(
    in_memory_engine: AsyncEngine,
    commission_config: SbxHabitatConfig,
    sbx_cleanup: AsyncExitStack,
) -> AsyncIterator[Octomate]:
    host = Octomate(
        config=OctomateConfig(
            habitats={"parent": commission_config, "child": commission_config}
        )
    )
    try:
        yield host
    finally:
        for pool in host.habitats.pools.values():
            for residence in pool.residences.values():
                assert isinstance(residence.habitat, SbxHabitat)
                sbx_cleanup.push_async_callback(remove_sandbox, residence.habitat)
        sbx_cleanup.push_async_callback(host.habitats.close)
