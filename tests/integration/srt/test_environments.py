"""Real SRT installation and reuse of a dependency without network or models."""

import os
from pathlib import Path

import pytest

from octomate.config.habitat import SrtHabitatConfig
from tests.habitat.test_environments import environment_cleanup as environment_cleanup
from tests.habitat.test_environments import (
    test_installed_package_survives_fresh_sessions_and_is_owner_scoped as test_installed_package_survives_fresh_sessions_and_is_owner_scoped,
)


@pytest.fixture
def environment_config() -> SrtHabitatConfig:
    return SrtHabitatConfig(
        executable=os.environ["SRT_TEST_EXECUTABLE"],
        reh_dir=Path(os.environ["SRT_TEST_REH"]),
    )
