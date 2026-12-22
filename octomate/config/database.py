"""Where the database lives, resolved once for the app engine and alembic alike."""

from __future__ import annotations

import os

from octomate_protocol.config import OCTOMATE_DATA_ROOT_ENV, data_root
from pydantic import Field
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)

from octomate.config.base import config_files

DEFAULT_DB_URL = "sqlite+aiosqlite:///.octomate/octomate.db"


def default_db_url() -> str:
    if not os.environ.get(OCTOMATE_DATA_ROOT_ENV):
        return DEFAULT_DB_URL
    return f"sqlite+aiosqlite:///{data_root() / 'octomate.db'}"


class DatabaseSettings(BaseSettings):
    """Where the database lives — one resolution shared by the app engine
    (octomate/database.py) and alembic (migrations/env.py). Sources, strongest
    first: the OCTOMATE_DB_URL environment variable, `db_url:` in the config
    home's octomate.yaml, `.env`, the SQLite default.

    Deliberately not `OctomateConfig`: instantiating that validates the whole
    app config (agents, channels, secrets), and migrations must not require a
    fully valid deployment just to find the database.

    The default lives under OCTOMATE_DATA_ROOT, or under the working directory's
    .octomate folder when no root is configured.
    """

    model_config = SettingsConfigDict(
        env_prefix="OCTOMATE_",
        env_file=".env",
        extra="ignore",
    )

    db_url: str = Field(default_factory=default_db_url)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Same source ordering as OctomateConfig: env beats yaml beats .env. Only
        # `octomate.yaml` carries `db_url`, but the whole search is passed so the
        # two settings classes cannot drift on where a home is.
        return (
            init_settings,
            env_settings,
            YamlConfigSettingsSource(settings_cls, yaml_file=config_files()),
            dotenv_settings,
            file_secret_settings,
        )


# The project-wide instance, resolved once at import — every consumer (the app
# engine, alembic) shares this object rather than re-reading the sources.
database_settings = DatabaseSettings()
