import asyncio
from logging.config import fileConfig

from alembic import context
from alembic.runtime.environment import NameFilterParentNames, NameFilterType
from sqlalchemy import pool
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import async_engine_from_config

from octomate.config.database import database_settings
from octomate.models import (
    Base,
)

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Migrations resolve the database exactly like the app does (octomate/database.py:
# OCTOMATE_DB_URL, then `db_url:` in octomate.yaml, then the SQLite default) —
# otherwise `alembic upgrade` silently targets alembic.ini's dev default no matter
# where the operator pointed the app. `%` is doubled because set_main_option
# interpolates configparser-style.
config.set_main_option("sqlalchemy.url", database_settings.db_url.replace("%", "%%"))

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None and config.get_section("loggers") is not None:
    fileConfig(config.config_file_name)

# add your model's MetaData object here
# for 'autogenerate' support
target_metadata = Base.metadata

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def include_name(
    name: str | None, type_: NameFilterType, parent_names: NameFilterParentNames
) -> bool:
    # FTS5 owns these tables; ordinary table comparison would generate drops.
    return type_ != "table" or name not in {
        "thread_messages_fts",
        "thread_messages_fts_data",
        "thread_messages_fts_idx",
        "thread_messages_fts_content",
        "thread_messages_fts_docsize",
        "thread_messages_fts_config",
    }


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=True,
        include_name=include_name,
        transactional_ddl=True if connection.dialect.name == "sqlite" else None,
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """In this scenario we need to create an Engine
    and associate a connection with the context.

    """

    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        connect_args={"autocommit": False}
        if make_url(database_settings.db_url).get_backend_name() == "sqlite"
        else {},
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""

    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
