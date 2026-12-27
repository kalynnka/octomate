"""Attachment reads across approval and re-entry through real SRT RPC."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from octomate import Octomate
from octomate.habitat.srt import SrtHabitat
from tests.agent.inkling.test_project_context import _db as _db
from tests.agent.inkling.test_project_context import (
    test_attachment_read_approval_and_thread_reentry as test_attachment_read_approval_and_thread_reentry,
)


@pytest.fixture
async def attachment_app(
    habitat: SrtHabitat, storage_root: Path
) -> AsyncIterator[Octomate]:
    app = Octomate()
    app.volumes.host_storage.root = storage_root
    manager = app.habitats["native"]
    manager.config = habitat.config
    try:
        yield app
    finally:
        await manager.close()
