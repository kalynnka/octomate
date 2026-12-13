"""Compare the ledger's FTS index and freeze reversible SQL in Alembic revisions."""

from __future__ import annotations

import re
from dataclasses import dataclass

from alembic.autogenerate import comparators, renderers
from alembic.autogenerate.api import AutogenContext
from alembic.operations import MigrateOperation
from alembic.operations.ops import UpgradeOps
from alembic.runtime.environment import NameFilterParentNames, NameFilterType
from alembic.util import CommandError

from octomate.models.thread import ThreadMessageFTS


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


@dataclass
class HistoryIndexOp(MigrateOperation):
    statements: tuple[str, ...]  # SQL frozen into the migration being generated.
    reverse_statements: tuple[str, ...]  # SQL restoring the inspected definition.

    def reverse(self) -> HistoryIndexOp:
        return HistoryIndexOp(self.reverse_statements, self.statements)

    def to_diff_tuple(self) -> tuple[str, str]:
        return ("rebuild_history_index", "thread_messages_fts")


@renderers.dispatch_for(HistoryIndexOp)
def render_history_index(
    context: AutogenContext, operation: HistoryIndexOp
) -> list[str]:
    return [f"op.execute({statement!r})" for statement in operation.statements]


def history_index_rebuild(definition: tuple[str, ...]) -> tuple[str, ...]:
    """Recreate only the derived index, deriving its backfill from its insert trigger."""
    drops = (
        "DROP TRIGGER IF EXISTS thread_messages_fts_delete",
        "DROP TRIGGER IF EXISTS thread_messages_fts_update",
        "DROP TRIGGER IF EXISTS thread_messages_fts_insert",
        "DROP TABLE IF EXISTS thread_messages_fts",
    )
    if not definition:
        return drops
    insert = next(
        (
            statement
            for statement in definition
            if "CREATE TRIGGER thread_messages_fts_insert" in statement
        ),
        None,
    )
    if insert is None:
        raise CommandError(
            "Cannot derive the history index backfill without thread_messages_fts_insert"
        )
    expression = re.search(r"VALUES\s*\(new\.id,\s*(.*?)\);", insert, re.DOTALL)
    if expression is None:
        raise ValueError("history insert trigger has no supported text expression")
    text = expression[1].replace("new.message_text", "message_text")
    backfill = (
        "INSERT INTO thread_messages_fts (message_id, message_text) "
        f"SELECT id, {text} FROM thread_messages "
        "WHERE message_text IS NOT NULL AND message_text != ''"
    )
    return (*drops, *definition, backfill)


@comparators.dispatch_for("schema")
def compare_history_index(
    context: AutogenContext, operations: UpgradeOps, schemas: set[str | None]
) -> None:
    connection = context.connection
    if connection is None or connection.dialect.name != "sqlite":
        return
    rows = connection.exec_driver_sql(
        "SELECT sql FROM sqlite_schema "
        "WHERE name = 'thread_messages_fts' OR "
        "(type = 'trigger' AND name IN "
        "('thread_messages_fts_insert', 'thread_messages_fts_update', "
        "'thread_messages_fts_delete')) ORDER BY name"
    ).scalars()
    previous = tuple(str(row).strip() for row in rows)
    desired = tuple(statement.strip() for statement in ThreadMessageFTS.index_sql)
    # SQLite preserves the SQL text but strips its surrounding whitespace.
    if sorted(previous) == sorted(desired):
        return
    operations.ops.append(
        HistoryIndexOp(history_index_rebuild(desired), history_index_rebuild(previous))
    )
