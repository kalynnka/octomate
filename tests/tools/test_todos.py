"""Inkling's local todo tools persist tasks in the run's conversation."""

import pytest
from pydantic_ai.messages import ToolReturn
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate.events import TodoSnapshotEvent
from octomate.schemas.todos import TodoItem
from octomate.tentacles.agent import AgentDeps
from tentacles.inkling.capabilities.todos import TodoCapability
from tests.support.managers import a_conversation_manager, a_thread


@pytest.fixture
async def todos(in_memory_engine: AsyncEngine) -> TodoCapability[AgentDeps]:
    conversation = await a_conversation_manager().ensure(
        await a_thread(), agent_tentacle_id="inkling"
    )
    return TodoCapability(conversation_id=conversation.id)


async def test_todos_survive_a_new_capability_in_the_same_conversation(
    todos: TodoCapability[AgentDeps],
) -> None:
    result = await todos.add_todo("Run tests", "Running tests")
    assert isinstance(result.metadata, TodoSnapshotEvent)
    assert result.metadata.conversation_id == todos.conversation_id
    [item] = result.metadata.items
    assert item.ref is not None
    resumed = TodoCapability(conversation_id=todos.conversation_id)
    assert f"[{item.ref}] Run tests" in await resumed.read_todos()
    other = await a_conversation_manager().ensure(
        await a_thread("bob"), agent_tentacle_id="inkling"
    )
    separate = TodoCapability(conversation_id=other.id)
    assert await separate.remove_todo(item.ref) == f"No todo with id '{item.ref}'."
    assert "Run tests" in await resumed.read_todos()


async def test_status_change_returns_the_complete_checklist(
    todos: TodoCapability[AgentDeps],
) -> None:
    await todos.write_todos(
        [
            TodoItem(id="one", content="Build", active_form="Building"),
            TodoItem(id="two", content="Test", active_form="Testing", parent_id="one"),
        ]
    )
    result = await todos.update_todo_status("two", "completed")
    assert isinstance(result, ToolReturn)
    assert isinstance(result.metadata, TodoSnapshotEvent)
    first, second = result.metadata.items
    assert first.status == "pending"
    assert second.parent_ref == first.ref
    assert second.status == "completed"
    stored = await todos.manager.get_todo(todos.conversation_id, "two")
    assert stored is not None
    assert stored.status == "completed"


async def test_write_todos_replaces_and_clears_the_checklist(
    todos: TodoCapability[AgentDeps],
) -> None:
    await todos.add_todo("Old", "Doing old")
    created = await todos.write_todos(
        [TodoItem(content="New", active_form="Doing new")]
    )
    assert isinstance(created.metadata, TodoSnapshotEvent)
    assert [item.content for item in created.metadata.items] == ["New"]
    cleared = await todos.write_todos([])
    assert isinstance(cleared.metadata, TodoSnapshotEvent)
    assert cleared.metadata.items == ()
    assert await todos.manager.list_todos(todos.conversation_id) == []


async def test_removing_a_subtask_preserves_its_parent(
    todos: TodoCapability[AgentDeps],
) -> None:
    await todos.write_todos(
        [TodoItem(id="one", content="Build", active_form="Building")]
    )
    created = await todos.add_subtask("one", "Test", "Testing")
    assert isinstance(created, ToolReturn)
    assert isinstance(created.metadata, TodoSnapshotEvent)
    parent, child = created.metadata.items
    assert child.parent_ref == parent.ref
    assert child.ref is not None
    removed = await todos.remove_todo(child.ref)
    assert isinstance(removed, ToolReturn)
    assert isinstance(removed.metadata, TodoSnapshotEvent)
    assert removed.metadata.items == (parent,)


async def test_dependencies_reject_cycles_and_block_unfinished_work(
    todos: TodoCapability[AgentDeps],
) -> None:
    await todos.write_todos(
        [
            TodoItem(id="one", content="Dig", active_form="Digging"),
            TodoItem(id="two", content="Fill", active_form="Filling"),
        ]
    )
    forward = await todos.set_dependency("two", "one")
    assert isinstance(forward, ToolReturn)
    assert isinstance(forward.metadata, TodoSnapshotEvent)
    assert forward.metadata.items[1].status == "blocked"
    assert (
        await todos.set_dependency("one", "two")
        == "Cannot add dependency: it would create a cycle."
    )
    assert (
        await todos.update_todo_status("two", "in_progress")
        == "Cannot start 'Fill' — it has incomplete dependencies."
    )
    available = await todos.get_available_tasks()
    assert "[one]" in available
    assert "[two]" not in available
    await todos.update_todo_status("one", "completed")
    assert isinstance(await todos.update_todo_status("two", "in_progress"), ToolReturn)
    assert "[two]" in await todos.get_available_tasks()
