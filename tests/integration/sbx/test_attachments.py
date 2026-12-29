"""Attachment reads across approval and re-entry through a disposable VM."""

import os
from collections.abc import AsyncIterator
from dataclasses import replace

import pytest

from octomate import Octomate
from octomate.config.habitat import SbxHabitatConfig
from octomate.habitat.sbx import SbxHabitat
from tests.agent.inkling.test_project_context import _db as _db
from tests.agent.inkling.test_project_context import (
    test_attachment_read_approval_and_thread_reentry as test_attachment_read_approval_and_thread_reentry,
)
from tests.integration.sbx import remove_sandbox


@pytest.fixture
async def attachment_app() -> AsyncIterator[Octomate]:
    image = os.environ.get("SBX_TEST_IMAGE")
    if not image:
        pytest.fail("Set SBX_TEST_IMAGE to the immutable SDK image reference")
    app = Octomate()
    app.habitats.pools["native"] = replace(
        app.habitats.pool("native"), config=SbxHabitatConfig(image=image)
    )
    try:
        yield app
    finally:
        await app.habitats.close()
        for pool in app.habitats.pools.values():
            for residence in pool.residences.values():
                assert isinstance(residence.habitat, SbxHabitat)
                await remove_sandbox(residence.habitat)
