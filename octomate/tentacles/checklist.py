"""Conversation-scoped display state for a native agent's task list."""

from collections.abc import Iterator
from dataclasses import dataclass
from typing import ClassVar

from pydantic import UUID7
from pydantic_ai.messages import ModelMessage

from octomate.events import TodoSnapshotEvent
from octomate.schemas.todos import TodoEntry


@dataclass
class NativeChecklist:
    metadata_key: ClassVar[str] = "todo_snapshot"

    conversation_id: UUID7
    snapshot: TodoSnapshotEvent | None = None

    def replace(self, items: tuple[TodoEntry, ...]) -> Iterator[TodoSnapshotEvent]:
        if self.snapshot is not None and self.snapshot.items == items:
            return
        self.snapshot = TodoSnapshotEvent(
            conversation_id=self.conversation_id, items=items
        )
        yield self.snapshot

    def record(self, message: ModelMessage) -> None:
        if self.snapshot is not None:
            message.metadata = {
                **(message.metadata or {}),
                self.metadata_key: self.snapshot.model_dump(mode="json"),
            }
