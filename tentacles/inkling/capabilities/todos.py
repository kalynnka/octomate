"""Inkling's conversation-scoped task list."""

from collections import Counter
from collections.abc import AsyncIterable
from dataclasses import dataclass, field
from typing import cast

from pydantic import UUID7
from pydantic_ai import AgentStreamEvent, RunContext
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import FunctionToolResultEvent, ToolReturn, ToolReturnPart
from pydantic_ai.toolsets import FunctionToolset

from octomate.events import TodoSnapshotEvent
from octomate.managers.todos import TodoManager
from octomate.schemas.todos import Todo, TodoItem, TodoWrite
from octomate.types.todos import STATUS_MARKERS, TodoStatus

TODO_INSTRUCTION = """\
## Task management

You have todo tools to plan and track multi-step work:
- `read_todos` — view the current tasks with their ids and statuses.
- `write_todos` — replace the whole list (use to lay out or restructure a plan).
- `add_todo` — append one task without disturbing the rest.
- `update_todo_status` — move a task between pending / in_progress / completed.
- `remove_todo` — delete a task by id.
- `add_subtask` / `set_dependency` / `get_available_tasks` — break tasks down,
  order them, and find what is unblocked.

Use them for non-trivial work (3+ steps). Keep exactly one task `in_progress`,
mark tasks `completed` immediately when done, and pass each task an imperative
`content` ("Run tests") plus a present-continuous `active_form` ("Running tests").
"""


def by_ref(todos: list[Todo]) -> dict[str, Todo]:
    return {todo.ref: todo for todo in todos}


def is_blocked(todo: Todo, todos_by_ref: dict[str, Todo]) -> bool:
    return any(
        (dep := todos_by_ref.get(ref)) is not None and dep.status != "completed"
        for ref in todo.depends_on
    )


def has_cycle(todos: list[Todo], todo_ref: str, depends_on_ref: str) -> bool:
    """Would making `todo_ref` depend on `depends_on_ref` create a cycle?"""
    todos_by_ref = by_ref(todos)
    visited: set[str] = set()

    def visit(current: str) -> bool:
        if current == todo_ref:
            return True
        if current in visited:
            return False
        visited.add(current)
        dep = todos_by_ref.get(current)
        if dep is None:
            return False
        return any(visit(ref) for ref in dep.depends_on)

    return visit(depends_on_ref)


def available_tasks(todos: list[Todo]) -> list[Todo]:
    todos_by_ref = by_ref(todos)
    return [
        todo
        for todo in todos
        if todo.status not in ("completed", "blocked")
        and not is_blocked(todo, todos_by_ref)
    ]


def render_todos(todos: list[Todo], *, hierarchical: bool) -> str:
    if hierarchical:
        children: dict[str | None, list[Todo]] = {}
        for todo in todos:
            children.setdefault(todo.parent_ref, []).append(todo)
        lines = ["Current todos (tree):"]
        counter = [0]

        def walk(parent: str | None, depth: int) -> None:
            for todo in children.get(parent, []):
                counter[0] += 1
                indent = "  " * depth
                marker = STATUS_MARKERS.get(todo.status, "[ ]")
                lines.append(
                    f"{indent}{counter[0]}. {marker} [{todo.ref}] {todo.content}"
                )
                if todo.depends_on:
                    lines.append(f"{indent}   depends on {', '.join(todo.depends_on)}")
                walk(todo.ref, depth + 1)

        walk(None, 0)
    else:
        lines = ["Current todos:"]
        for index, todo in enumerate(todos, 1):
            marker = STATUS_MARKERS.get(todo.status, "[ ]")
            lines.append(f"{index}. {marker} [{todo.ref}] {todo.content}")
            if todo.parent_ref:
                lines.append(f"   (subtask of {todo.parent_ref})")
            if todo.depends_on:
                lines.append(f"   (depends on {', '.join(todo.depends_on)})")

    counts = Counter(todo.status for todo in todos)
    summary = (
        f"\nSummary: {counts['completed']} completed, {counts['blocked']} blocked, "
        f"{counts['in_progress']} in progress, {counts['pending']} pending"
    )
    return "\n".join(lines) + summary


@dataclass(kw_only=True)
class TodoCapability[DepsT](AbstractCapability[DepsT]):
    """Offer deferred todo tools bound to the conversation driving this run."""

    conversation_id: UUID7
    manager: TodoManager = field(default_factory=TodoManager)
    id: str | None = "todos"
    description: str | None = (
        "Plan and track work with three or more steps across turns in this conversation."
    )
    defer_loading: bool = True

    def get_instructions(self) -> str:
        return TODO_INSTRUCTION

    def get_toolset(self) -> FunctionToolset[DepsT]:
        return FunctionToolset(
            [
                self.read_todos,
                self.write_todos,
                self.add_todo,
                self.update_todo_status,
                self.remove_todo,
                self.add_subtask,
                self.set_dependency,
                self.get_available_tasks,
            ],
            id=self.id,
            sequential=True,
        )

    async def wrap_run_event_stream(
        self, ctx: RunContext[DepsT], *, stream: AsyncIterable[AgentStreamEvent]
    ) -> AsyncIterable[AgentStreamEvent]:
        async for event in stream:
            yield event
            if (
                isinstance(event, FunctionToolResultEvent)
                and isinstance(event.part, ToolReturnPart)
                and isinstance(event.part.metadata, TodoSnapshotEvent)
            ):
                yield cast(AgentStreamEvent, event.part.metadata)

    async def changed(
        self, message: str, todos: list[Todo] | None = None
    ) -> ToolReturn[str]:
        if todos is None:
            todos = await self.manager.list_todos(self.conversation_id)
        snapshot = TodoSnapshotEvent.model_validate(
            {"conversation_id": self.conversation_id, "items": todos}
        )
        return ToolReturn(return_value=message, metadata=snapshot)

    async def read_todos(self, hierarchical: bool = False) -> str:
        """List the current todos with their ids and statuses."""
        todos = await self.manager.list_todos(self.conversation_id)
        if not todos:
            return "No todos yet. Use write_todos or add_todo to create some."
        return render_todos(todos, hierarchical=hierarchical)

    async def write_todos(self, todos: list[TodoItem]) -> ToolReturn[str]:
        """Replace the whole todo list with `todos`."""
        items: list[TodoWrite] = [
            TodoWrite(
                content=item.content,
                status=item.status,
                active_form=item.active_form,
                ref=item.id,
                parent_ref=item.parent_id,
                depends_on=item.depends_on,
            )
            for item in todos
        ]
        _, created = await self.manager.write_todos(self.conversation_id, items)
        return await self.changed(f"Wrote {len(created)} todos.", created)

    async def add_todo(self, content: str, active_form: str) -> ToolReturn[str]:
        """Append a single new todo (status pending)."""
        todo = await self.manager.add_todo(
            self.conversation_id, content=content, active_form=active_form
        )
        return await self.changed(f"Added '{content}' (id: {todo.ref}).")

    async def update_todo_status(
        self, todo_id: str, status: TodoStatus
    ) -> str | ToolReturn[str]:
        """Change a todo's status by id."""
        conv = self.conversation_id
        if status == "in_progress":
            tasks = by_ref(await self.manager.list_todos(conv))
            previous = tasks.get(todo_id)
            if previous is not None and is_blocked(previous, tasks):
                return (
                    f"Cannot start '{previous.content}' — it has incomplete "
                    "dependencies."
                )
        updated = await self.manager.update_todo(conv, todo_id, status=status)
        if updated is None:
            return f"No todo with id '{todo_id}'."
        return await self.changed(f"Updated '{updated.content}' → {status}.")

    async def remove_todo(self, todo_id: str) -> str | ToolReturn[str]:
        """Delete a todo by id."""
        removed = await self.manager.remove_todo(self.conversation_id, todo_id)
        if removed is None:
            return f"No todo with id '{todo_id}'."
        return await self.changed(f"Removed '{removed.content}'.")

    async def add_subtask(
        self, parent_id: str, content: str, active_form: str
    ) -> str | ToolReturn[str]:
        """Add a subtask under an existing todo."""
        conv = self.conversation_id
        parent = await self.manager.get_todo(conv, parent_id)
        if parent is None:
            return f"No parent todo with id '{parent_id}'."
        todo = await self.manager.add_todo(
            conv, content=content, active_form=active_form, parent_ref=parent_id
        )
        return await self.changed(
            f"Added subtask '{content}' (id: {todo.ref}, parent: {parent_id})."
        )

    async def set_dependency(
        self, todo_id: str, depends_on_id: str
    ) -> str | ToolReturn[str]:
        """Make `todo_id` depend on `depends_on_id` (blocks it until that completes)."""
        conv = self.conversation_id
        todos = await self.manager.list_todos(conv)
        todos_by_ref = by_ref(todos)
        todo = todos_by_ref.get(todo_id)
        dependency = todos_by_ref.get(depends_on_id)
        if todo is None:
            return f"No todo with id '{todo_id}'."
        if dependency is None:
            return f"No todo with id '{depends_on_id}'."
        if todo_id == depends_on_id:
            return "A todo cannot depend on itself."
        if has_cycle(todos, todo_id, depends_on_id):
            return "Cannot add dependency: it would create a cycle."
        if depends_on_id in todo.depends_on:
            return "That dependency already exists."
        new_status: TodoStatus = todo.status
        if dependency.status != "completed" and todo.status not in (
            "completed",
            "blocked",
        ):
            new_status = "blocked"
        updated = await self.manager.update_todo(
            conv,
            todo_id,
            depends_on=[*todo.depends_on, depends_on_id],
            status=new_status,
        )
        if updated is None:
            return f"No todo with id '{todo_id}'."
        message = f"'{todo.content}' now depends on '{dependency.content}'."
        if new_status == "blocked" and todo.status != "blocked":
            message += " Task blocked until the dependency completes."
        return await self.changed(message)

    async def get_available_tasks(self) -> str:
        """List tasks with no incomplete dependencies (workable now)."""
        available = available_tasks(await self.manager.list_todos(self.conversation_id))
        if not available:
            return "No available tasks — all are completed or blocked."
        lines = ["Available tasks:"]
        for index, todo in enumerate(available, 1):
            marker = STATUS_MARKERS.get(todo.status, "[ ]")
            lines.append(f"{index}. {marker} [{todo.ref}] {todo.content}")
        return "\n".join(lines)
