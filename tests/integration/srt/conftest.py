"""Disposable owner storage with real SRT confinement and no model credentials."""

import os
import platform
from collections.abc import AsyncGenerator, Iterator
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from uuid_utils.compat import uuid7

from octomate.config.habitat import SrtHabitatConfig
from octomate.habitat.srt import SrtHabitat


@pytest.fixture
def storage_root() -> Iterator[Path]:
    # Keep SRT's per-owner Unix socket below the macOS path limit.
    with TemporaryDirectory(dir="/tmp") as root:
        yield Path(root).resolve()


@pytest.fixture
async def habitat(tmp_path: Path) -> AsyncGenerator[SrtHabitat]:
    if platform.system() != "Darwin":
        pytest.skip("SRT habitat is currently qualified for macOS only")
    executable = os.environ.get("SRT_TEST_EXECUTABLE")
    directory = os.environ.get("SRT_TEST_REH")
    if not executable or not directory:
        pytest.fail("Set SRT_TEST_EXECUTABLE and SRT_TEST_REH for SRT acceptance")
    habitat = SrtHabitat(
        mode="workspace",
        config=SrtHabitatConfig(executable=executable, reh_dir=Path(directory)),
        user_id=uuid7(),
        host_path=tmp_path,
    )
    try:
        await habitat.prepare()
        yield habitat
    finally:
        await habitat.stop()
    assert not habitat.processes
