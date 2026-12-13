"""Confirmed Claude Code task mutations, correlated with their tool calls."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Literal, Self

from pydantic import UUID7, BaseModel, Field, TypeAdapter, ValidationError
from pydantic_ai.messages import ToolCallPart

from octomate.events import TodoSnapshotEvent
from octomate.managers.conversation import ConversationManager
from octomate.schemas.todos import TodoEntry
from octomate.tentacles.checklist import NativeChecklist
from octomate.types.json import JsonObject


class ClaudeTodo(BaseModel):
    content: str
    status: Literal["pending", "in_progress", "completed"]
    active_form: str = Field(default="", alias="activeForm")


class TaskUpdate(BaseModel):
    task_id: str = Field(alias="taskId", min_length=1)
    subject: str | None = None
    active_form: str | None = Field(default=None, alias="activeForm")
    status: Literal["pending", "in_progress", "completed", "deleted"] | None = None


todos_adapter = TypeAdapter(list[ClaudeTodo])


@dataclass
class ClaudeChecklist(NativeChecklist):
    pending: dict[str, ToolCallPart] = field(default_factory=dict)

    @classmethod
    async def load(
        cls, conversations: ConversationManager, conversation_id: UUID7
    ) -> Self:
        value = await conversations.latest_request_metadata(
            conversation_id, cls.metadata_key
        )
        snapshot = (
            TodoSnapshotEvent.model_validate(value) if value is not None else None
        )
        return cls(conversation_id, snapshot)

    def complete(
        self, call_id: str, result: JsonObject | None, *, failed: bool
    ) -> Iterator[TodoSnapshotEvent]:
        call = self.pending.pop(call_id, None)
        if failed or call is None or not isinstance(call.args, dict):
            return
        if result is not None and result.get("success") is False:
            return
        args = call.args
        if call.tool_name == "TodoWrite":
            try:
                todos = todos_adapter.validate_python(
                    result["newTodos"]
                    if result is not None and "newTodos" in result
                    else args.get("todos")
                )
            except ValidationError:
                return
            yield from self.replace(
                tuple(TodoEntry.model_validate(todo) for todo in todos)
            )
            return
        if result is None:
            return
        items = self.snapshot.items if self.snapshot else ()
        if call.tool_name == "TaskCreate":
            task = result.get("task")
            if not isinstance(task, dict):
                return
            ref = task.get("id")
            subject = task.get("subject")
            active = args.get("activeForm", "")
            if (
                not isinstance(ref, str)
                or not ref
                or not isinstance(subject, str)
                or not isinstance(active, str)
            ):
                return
            if any(item.ref == ref for item in items):
                return
            entry = TodoEntry(
                ref=ref, content=subject, active_form=active, status="pending"
            )
            yield from self.replace((*items, entry))
            return
        if result.get("success") is not True:
            return
        try:
            patch = TaskUpdate.model_validate(args)
        except ValidationError:
            return
        fields = result.get("updatedFields")
        if result.get("taskId") != patch.task_id or not isinstance(fields, list):
            return
        for index, old in enumerate(items):
            if old.ref != patch.task_id:
                continue
            if "deleted" in fields:
                yield from self.replace(items[:index] + items[index + 1 :])
                return
            entry = TodoEntry(
                ref=old.ref,
                content=patch.subject
                if "subject" in fields and patch.subject is not None
                else old.content,
                active_form=patch.active_form
                if "activeForm" in fields and patch.active_form is not None
                else old.active_form,
                status=patch.status
                if "status" in fields and patch.status not in (None, "deleted")
                else old.status,
            )
            yield from self.replace((*items[:index], entry, *items[index + 1 :]))
            return
