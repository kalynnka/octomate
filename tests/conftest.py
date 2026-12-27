from __future__ import annotations

import os
import shutil
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock

import logfire
import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from argon2 import PasswordHasher
from logfire.testing import TestExporter
from octomate_cli.config import cli_settings
from opentelemetry.propagate import get_global_textmap, set_global_textmap
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.sampling import ALWAYS_OFF
from pydantic_ai import Conversation as PydanticConversation
from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.models import override_allow_model_requests
from pydantic_ai_harness.step_persistence import InMemoryStepStore
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

import octomate.database as database
import octomate.managers.auth as auth_manager
from octomate.config.base import OCTOMATE_HOME_ENV
from octomate.managers.conversation import ConversationStore
from octomate.models import Base
from octomate.schemas.base import sqlalchemy_materia
from octomate.schemas.messages import ModelRequest, ModelResponse
from octomate.tentacles.feelers import status
from tentacles.inkling import InklingTentacle
from tentacles.inkling.capabilities.persistence import StepPersistence
from tests.support.config import ISOLATED_HOME, without_dotenv
from tests.support.managers import FakeConversationManager

HISTORY_MIGRATIONS = ScriptDirectory.from_config(
    Config(str(Path(__file__).resolve().parents[1] / "octomate/migrations/alembic.ini"))
).get_revisions(("9c5cd2f0c70d", "ed9bae19879a"))


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--srt",
        action="store_true",
        help="Run real macOS SRT confinement checks; requires SRT_TEST_EXECUTABLE.",
    )
    parser.addoption(
        "--sbx",
        action="store_true",
        help="Run disposable local sbx VM checks; requires SBX_TEST_IMAGE by digest.",
    )
    parser.addoption(
        "--native-sandbox",
        action="store_true",
        help="Run the manual native sandbox integration tests with synthetic fixtures.",
    )
    parser.addoption(
        "--migration-base",
        default="origin/main",
        help="The git ref whose migrations this tree's must extend (default: origin/main).",
    )


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    if collection_path == Path(__file__).parent / "integration" / "srt":
        return not config.getoption("--srt")
    if collection_path == Path(__file__).parent / "integration" / "sbx":
        return not config.getoption("--sbx")
    if collection_path == Path(__file__).parent / "integration" / "native_sandbox":
        return not config.getoption("--native-sandbox")
    return None


@pytest.fixture
def span_exporter() -> Iterator[TestExporter]:
    """Capture spans only for the requesting test, including across async tasks."""
    previous = get_global_textmap()
    exporter = TestExporter()
    logfire.configure(
        send_to_logfire=False,
        console=False,
        metrics=False,
        distributed_tracing=False,
        additional_span_processors=[SimpleSpanProcessor(exporter)],
    )
    try:
        yield exporter
    finally:
        logfire.configure(
            send_to_logfire=False,
            console=False,
            metrics=False,
            sampling=logfire.SamplingOptions(head=ALWAYS_OFF),
        )
        set_global_textmap(previous)


@pytest.fixture(autouse=True)
def no_model_requests(request: pytest.FixtureRequest) -> Iterator[None]:
    """Unit tests use scripted models; only explicitly live tests may call providers."""
    live = request.node.get_closest_marker("trigger") is not None
    with override_allow_model_requests(live):
        yield


@pytest.fixture(autouse=True)
def inkling_session_names(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Scripted turns supply foreground responses only; naming has its own tests."""
    naming = AsyncMock()
    monkeypatch.setattr(InklingTentacle, "sync_session_name", naming)
    return naming


@pytest.fixture(autouse=True)
def plain_status_phrases(monkeypatch: pytest.MonkeyPatch) -> None:
    """Status phrases are drawn at random; a test reads the first of each pool."""
    monkeypatch.setattr(status, "choice", lambda pool: pool[0])


@pytest.fixture(autouse=True)
def cheap_password_hashing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Argon2id at its minimum cost rather than its 64 MiB default, which spends
    ~80ms per hash — and every `AuthManager` hashes a dummy password on creation."""
    monkeypatch.setattr(
        auth_manager,
        "PasswordHasher",
        partial(PasswordHasher, time_cost=1, memory_cost=8, parallelism=1),
    )


@pytest.fixture(autouse=True)
def fake_conversation_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """Graph-only fakes keep conversation saves in memory; real stores run unchanged."""
    record = ConversationStore.record_conversation

    async def record_conversation(
        store: ConversationStore, conversation: PydanticConversation
    ) -> list[ModelRequest | ModelResponse]:
        if isinstance(store.manager, FakeConversationManager):
            return await store.manager.record_conversation(conversation)
        return await record(store, conversation)

    monkeypatch.setattr(ConversationStore, "record_conversation", record_conversation)

    async def in_memory_steps[DepsT](
        capability: StepPersistence[DepsT], ctx: RunContext[DepsT]
    ) -> AbstractCapability[DepsT]:
        if isinstance(capability.archive.manager, FakeConversationManager):
            capability = replace(capability, store=InMemoryStepStore())
        return await super(StepPersistence, capability).for_run(ctx)

    monkeypatch.setattr(StepPersistence, "for_run", in_memory_steps)


@pytest.fixture(scope="session", autouse=True)
def isolated_config() -> Iterator[None]:
    """No test reads the developer's config home or their environment.

    `./.octomate/` and `~/.octomate/` are both gitignored, so a suite that read
    either would assert against whatever this machine holds — green here, red on a
    bare checkout. `OCTOMATE_HOME` is obeyed without probing, which is what makes
    pointing it at `tests/config/` total for yaml: it covers `OctomateConfig`,
    `DatabaseSettings`, and anything the CLI builds several frames down.

    Three sources, three defences: the home moves the yaml, `OCTOMATE` covers the
    exported variables of both settings classes, and `without_dotenv` drops `.env`,
    which neither of the others reaches. The live suites under tests/trigger opt
    back out.
    """
    with pytest.MonkeyPatch.context() as patch:
        for name in [
            name
            for name in os.environ
            # `OCTOMATE_DB_URL` is the harness's own, from pyproject's `env`. Clearing
            # it would send a freshly built `DatabaseSettings` back to the real
            # database; the tests that exercise it manage the variable themselves.
            if name.startswith("OCTOMATE") and name != "OCTOMATE_DB_URL"
        ]:
            patch.delenv(name)
        patch.setenv(OCTOMATE_HOME_ENV, str(ISOLATED_HOME))
        with without_dotenv():
            yield


@pytest.fixture(autouse=True)
def isolated_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No test writes into the developer's checkout.

    Octomate keeps derived state under `.octomate/` relative to its working
    directory — a project's mirror, a thread's workspace — so a suite left in the repo
    syncs a test's throwaway project into the operator's own mirror and forks into
    their workspaces. Per test rather than per session, so two tests declaring a
    project of one name cannot land on one mirror either.

    Nothing the suite reads depends on where the working directory is: paths resolve
    from `__file__` or a `tmp_path`, and the config home comes from `OCTOMATE_HOME`
    above. The live suites under tests/trigger opt back out, since discovering this
    machine's own config home means probing the checkout.
    """
    monkeypatch.chdir(tmp_path)


@pytest.fixture(autouse=True)
def fresh_cli_settings() -> Iterator[None]:
    """The client config is one object per process, and a process is one command or
    one hook. This suite is the exception — it plays hundreds, each with its own
    environment, home and working directory — so the cache is dropped between them.

    Cleared after as well as before: a test that resolved the config leaves an object
    built from its own `tmp_path`, and the next one to read it must not inherit that.
    """
    cli_settings.cache_clear()
    yield
    cli_settings.cache_clear()


@pytest.fixture(scope="session")
async def database_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build the empty schema once per worker and close WAL before copying it."""

    def create_schema(connection: Connection) -> None:
        Base.metadata.create_all(connection)
        # Run the same history-search migration used by deployments.
        with Operations.context(MigrationContext.configure(connection)):
            for revision in HISTORY_MIGRATIONS:
                revision.module.upgrade()

    path = tmp_path_factory.mktemp("database-template") / "octomate-test.db"
    engine = database.create_engine(f"sqlite+aiosqlite:///{path}")
    async with engine.begin() as conn:
        await conn.run_sync(create_schema)
    await engine.dispose()
    return path


@pytest.fixture
async def in_memory_engine(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    database_template: Path,
) -> AsyncIterator[AsyncEngine]:
    """A throwaway SQLite DB with all tables created, wired into `async_session`.

    On disk under the test's own `tmp_path`, not `:memory:`. SQLAlchemy pools an
    in-memory SQLite with `StaticPool` — every session in the process shares one
    connection, because a second connection would open a second, empty database.
    Two sessions open at once then interleave each other's transactions, which is
    nothing like the `AsyncAdaptedQueuePool` production runs on and can leave a
    write rolled out from under a reader. A file gets each session its own
    connection and the WAL pragmas `create_engine` sets, so the concurrency a test
    sees is the concurrency production sees.

    Each test copies the closed, empty template into its own directory, so rows
    and schema changes stay isolated without rebuilding every table each time.
    """
    shutil.copyfile(database_template, tmp_path / "octomate-test.db")
    engine = database.create_engine(f"sqlite+aiosqlite:///{tmp_path}/octomate-test.db")

    maker = async_sessionmaker(
        engine,
        class_=database.AsyncSession,
        expire_on_commit=False,
    )

    database.engine.cache_clear()
    database.session_maker.cache_clear()
    monkeypatch.setattr(database, "engine", lambda: engine)
    monkeypatch.setattr(database, "session_maker", lambda: maker)

    with sqlalchemy_materia:
        yield engine

    await engine.dispose()
