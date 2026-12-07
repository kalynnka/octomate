"""Real SBX installation and reuse of a dependency without network or models."""

import os

import pytest

from octomate.config.habitat import SbxHabitatConfig
from tests.habitat.test_environments import environment_cleanup as environment_cleanup
from tests.habitat.test_environments import (
    test_installed_package_survives_fresh_sessions_and_is_owner_scoped as test_installed_package_survives_fresh_sessions_and_is_owner_scoped,
)


@pytest.fixture
def environment_config() -> SbxHabitatConfig:
    return SbxHabitatConfig(image=os.environ["SBX_TEST_IMAGE"])
