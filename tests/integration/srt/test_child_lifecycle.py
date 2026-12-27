"""The commissioned-child lifecycle matrix against real SRT workspace execution."""

import os
from pathlib import Path

import pytest

from octomate.config.habitat import SrtHabitatConfig
from tests.habitat.test_child_lifecycle import commission_timeout as commission_timeout
from tests.habitat.test_child_lifecycle import host as host
from tests.habitat.test_child_lifecycle import (
    test_child_lifecycle_preserves_peer_and_parentage as test_child_lifecycle_preserves_peer_and_parentage,
)


@pytest.fixture
def commission_config() -> SrtHabitatConfig:
    executable = os.environ.get("SRT_TEST_EXECUTABLE")
    if not executable:
        pytest.fail("Set SRT_TEST_EXECUTABLE to the installed SRT executable")
    return SrtHabitatConfig(
        executable=executable, reh_dir=Path(os.environ["SRT_TEST_REH"])
    )
