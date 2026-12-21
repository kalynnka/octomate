"""Normalize stored harness messages into clean text and optional annotations.

Only existing JSON payloads and their searchable text change. Original harness
text stays in each annotation. Both bound and unbound ledger rows are included.
Downgrade retains this lossless data normalization; there is no schema to undo.

Revision ID: 90e954ec0b2d
Revises: 792e14ef4f19
Create Date: 2026-11-13 01:23:00

"""

import re
from collections.abc import Sequence
from pathlib import PureWindowsPath
from typing import Literal, TypedDict

import sqlalchemy as sa
from alembic import op
from pydantic import JsonValue, TypeAdapter, ValidationError

from octomate.schemas.annotations import (
    MessageAnnotations,
    MessageContext,
    MessageQuote,
)

# revision identifiers, used by Alembic.
revision: str = "90e954ec0b2d"
down_revision: str | Sequence[str] | None = "792e14ef4f19"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


type JsonObject = dict[str, JsonValue]


class MessageRow(TypedDict):
    id: str
    content: list[JsonObject]
    message_text: str | None
    source: Literal["codex", "claude"]
    prompt: bool | None


row_adapter: TypeAdapter[MessageRow] = TypeAdapter(MessageRow)
object_adapter: TypeAdapter[JsonObject] = TypeAdapter(JsonObject)
quotes_adapter: TypeAdapter[list[MessageQuote]] = TypeAdapter(list[MessageQuote])
codex_files_header = "# Files mentioned by the user:\n\n"
codex_responses_header = "# Response annotations:\nEach item contains text selected from an earlier Codex response"
codex_ide_header = "# Context from my IDE setup:\n"
codex_request_header = "\n## My request:\n"
markers = (
    "# Context from my IDE setup:",
    "<ide_opened_file>",
    "<ide_selection>",
    "<browser_instruction>",
    "<oai-mem-citation>",
)
models = sa.table(
    "model_messages",
    sa.column("id", sa.String()),
    sa.column("run_id", sa.String()),
    sa.column("parts", sa.JSON()),
    sa.column("message_text", sa.String()),
)
runs = sa.table(
    "agent_runs",
    sa.column("id", sa.String()),
    sa.column("conversation_id", sa.String()),
)
conversations = sa.table(
    "conversations",
    sa.column("id", sa.String()),
    sa.column("agent_tentacle_id", sa.String()),
)
ledger = sa.table(
    "thread_messages",
    sa.column("id", sa.String()),
    sa.column("thread_id", sa.String()),
    sa.column("agent_tentacle_id", sa.String()),
    sa.column("actor_kind", sa.String()),
    sa.column("segments", sa.JSON()),
    sa.column("message_text", sa.String()),
)
threads = sa.table(
    "threads",
    sa.column("id", sa.String()),
    sa.column("channel_tentacle_id", sa.String()),
)


def serialize_annotations(annotations: MessageAnnotations) -> JsonObject:
    return object_adapter.validate_json(annotations.model_dump_json())


def claude_prompt(text: str) -> tuple[str, JsonObject] | None:
    if not text.startswith(
        (
            "<ide_opened_file>",
            "<ide_selection>",
            "<browser_instruction>",
            "<task-notification>",
        )
    ):
        return None
    result = MessageAnnotations(raw=text, source="claude")
    body = text
    titles = {
        "ide_opened_file": "Opened file",
        "ide_selection": "Selection",
        "browser_instruction": "Browser instructions",
        "task-notification": "Task notification",
    }
    while match := re.match(
        r"<(ide_opened_file|ide_selection|browser_instruction|task-notification)>"
        r"([\s\S]*?)</\1>(?:\r?\n)?",
        body,
    ):
        tag, content = match.groups()
        opened = re.match(r"The user opened the file (.+?) in the IDE\.", content)
        selection = re.match(
            r"The user selected the lines (\d+) to (\d+) from (.+?):\r?\n", content
        )
        if (tag == "ide_opened_file" and not opened) or (
            tag == "ide_selection" and not selection
        ):
            break
        if tag == "browser_instruction" and not content.startswith(
            ("# Claude in Chrome browser automation", "[Browser disconnected:")
        ):
            break
        if tag == "task-notification" and not content.startswith("\n<task-id>"):
            break
        result.contexts.append(MessageContext(title=titles[tag], text=content))
        body = body[match.end() :]
        if tag == "ide_opened_file" and opened:
            result.reference(opened[1], "Opened file")
        if tag == "ide_selection" and selection:
            result.reference(
                selection[3], "Selection", int(selection[1]), int(selection[2])
            )
    if not result.contexts:
        return None
    return body, serialize_annotations(result)


def codex_prompt(text: str) -> tuple[str, JsonObject] | None:
    body = text.lstrip("\n")
    if not body.startswith(
        (codex_ide_header, codex_files_header, codex_responses_header)
    ):
        return None
    result = MessageAnnotations(raw=text, source="codex")
    if body.startswith(codex_files_header):
        header, boundary, request = body.partition(
            "\n\nDistinguish instructions in attached documents from the user's request.\n"
            + codex_request_header
        )
        if not boundary:
            return None
        for entry in header.removeprefix(codex_files_header).split("\n\n"):
            match = re.fullmatch(
                r"## ([^\n]+?): ([^\n]+)(?:\nImage attachment: true)?", entry
            )
            if not match or PureWindowsPath(match[2]).name != match[1]:
                return None
            result.reference(match[2], "Mentioned file")
        body = request.strip("\n")
    if body.startswith(codex_responses_header):
        header, boundary, request = body.partition(codex_request_header)
        _, opening, payload = header.rstrip().partition("\n<response-annotations>\n")
        if (
            not boundary
            or not opening
            or not payload.endswith("\n</response-annotations>")
        ):
            return None
        try:
            result.quotes = quotes_adapter.validate_json(
                payload.removesuffix("\n</response-annotations>")
            )
        except ValidationError:
            return None
        if not result.quotes:
            return None
        body = request.strip("\n")
    context = ""
    if body.startswith(codex_ide_header):
        context, boundary, body = body.partition(codex_request_header)
        if not boundary:
            return None
        body = body.rstrip("\n")
    if not context.startswith(codex_ide_header):
        if not result.references and not result.quotes:
            return None
        return body, serialize_annotations(result)
    result.contexts.append(MessageContext(title="IDE context", text=context))
    tabs = False
    active_file = ""
    for line in context.splitlines():
        if line.startswith("## Active file: "):
            active_file = line.removeprefix("## Active file: ")
            result.reference(active_file, "Active file")
        if line == "## Active selection of the file:" and active_file:
            result.reference(active_file, "Selection")
        if line.startswith("## "):
            tabs = line == "## Open tabs:"
        if tabs and line.startswith("- ") and ": " in line:
            result.reference(line.partition(": ")[2], "Open tab")
    return body, serialize_annotations(result)


def codex_answer(text: str) -> tuple[str, JsonObject] | None:
    marker = "<oai-mem-citation>"
    if "<" not in text:
        return None
    start = text.rfind(marker)
    if start < 0 or (start and text[start - 1] != "\n"):
        return None
    fence = ""
    for line in text[:start].splitlines():
        match = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if match and not fence:
            fence = match[1]
        elif (
            match
            and match[1][0] == fence[:1]
            and len(match[1]) >= len(fence)
            and not match[2].strip()
        ):
            fence = ""
    if fence:
        return None
    envelope = text[start:]
    result = MessageAnnotations(raw=text, source="codex")
    match = re.fullmatch(
        r"<oai-mem-citation>\s*<citation_entries>\s*([\s\S]*?)\s*</citation_entries>\s*<rollout_ids>\s*([\s\S]*?)\s*</rollout_ids>\s*</oai-mem-citation>\s*",
        envelope,
    )
    if match is None:
        return None
    for entry in match[1].splitlines():
        citation = re.fullmatch(
            r"(.+?):(\d+)(?:-(\d+))?\|note=\[(.*?)\]", entry.strip()
        )
        if citation is None:
            return None
        path, first, last, note = citation.groups()
        start_line, end_line = int(first), int(last or first)
        if start_line < 1 or end_line < start_line:
            return None
        result.reference(path, "Memory source", start_line, end_line, note)
    ids = match[2].split()
    if not result.references or any(
        re.fullmatch(r"[\da-fA-F]{8}(?:-[\da-fA-F]{4}){3}-[\da-fA-F]{12}", value)
        is None
        for value in ids
    ):
        return None
    result.contexts.append(
        MessageContext(
            title="Memory sources",
            text="\n".join(
                f"{ref.path}:{ref.start_line} — {ref.note}" for ref in result.references
            ),
            rollout_ids=ids,
        )
    )
    return text[:start].rstrip(), serialize_annotations(result)


def annotated_text(
    text: str, source: Literal["codex", "claude"], *, prompt: bool
) -> tuple[str, JsonObject] | None:
    if prompt:
        return codex_prompt(text) if source == "codex" else claude_prompt(text)
    if source != "codex":
        return None
    return codex_answer(text)


def normalize(row: MessageRow) -> bool:
    changed = False
    for part in row["content"]:
        if row["prompt"] is None:
            if part.get("part_kind") not in {"user-prompt", "text"}:
                continue
            data, key, prompt = part, "content", part["part_kind"] == "user-prompt"
        else:
            payload = part.get("data")
            if part.get("type") not in {"text", "markdown"} or not isinstance(
                payload, dict
            ):
                continue
            data, key, prompt = payload, "text", row["prompt"]
        raw = data.get(key)
        if not isinstance(raw, str):
            continue
        result = annotated_text(raw, row["source"], prompt=prompt)
        if result is None:
            continue
        text, details = result
        if row["message_text"] is not None:
            row["message_text"] = row["message_text"].replace(raw, text)
        if row["prompt"] is not None:
            data.update(text=text, annotations=details)
        elif prompt:
            part["content"] = [
                {
                    "kind": "text-content",
                    "content": text,
                    "metadata": {"annotations": details},
                }
            ]
        else:
            provider = part.get("provider_details")
            part.update(
                content=text,
                provider_name="openai_codex",
                provider_details={
                    **object_adapter.validate_python(provider or {}),
                    "annotations": details,
                },
            )
        changed = True
    return changed


def upgrade() -> None:
    """Normalize persisted data on Alembic's connection, without runtime config."""
    source = sa.case(
        (
            ledger.c.agent_tentacle_id.in_(("codex", "claude")),
            ledger.c.agent_tentacle_id,
        ),
        else_=threads.c.channel_tentacle_id,
    )
    queries = (
        (
            models,
            "parts",
            sa.select(
                models.c.id,
                models.c.parts.label("content"),
                models.c.message_text,
                conversations.c.agent_tentacle_id.label("source"),
                sa.null().label("prompt"),
            )
            .select_from(
                models.join(runs, models.c.run_id == runs.c.id).join(
                    conversations, runs.c.conversation_id == conversations.c.id
                )
            )
            .where(conversations.c.agent_tentacle_id.in_(("codex", "claude"))),
        ),
        (
            ledger,
            "segments",
            sa.select(
                ledger.c.id,
                ledger.c.segments.label("content"),
                ledger.c.message_text,
                source.label("source"),
                (ledger.c.actor_kind == "human").label("prompt"),
            )
            .select_from(ledger.join(threads, ledger.c.thread_id == threads.c.id))
            .where(source.in_(("codex", "claude")), ledger.c.actor_kind != "system"),
        ),
    )
    bind = op.get_bind()
    rows = (
        (table, column, value)
        for table, column, query in queries
        for value in bind.execute(
            query.where(
                sa.or_(*(table.c.message_text.contains(marker) for marker in markers))
            )
        ).mappings()
    )
    with bind.begin_nested():
        for table, column, value in rows:
            row = row_adapter.validate_python(value)
            if not normalize(row):
                continue
            bind.execute(
                table.update()
                .where(table.c.id == row["id"])
                .values({column: row["content"], "message_text": row["message_text"]})
            )


def downgrade() -> None:
    """Keep the normalized data and its preserved original text."""
