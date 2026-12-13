import pytest
from pydantic import ValidationError
from uuid_utils.compat import uuid7

from octomate.events import TodoSnapshotEvent, to_wire, wire_event_adapter
from octomate.schemas.todos import TodoEntry


def test_native_checklists_round_trip_in_provider_order_without_inventing_ids() -> None:
    first = TodoEntry(content="Build", status="completed")
    second = TodoEntry(content="Test", status="in_progress")
    conversation_id = uuid7()
    for items in ((first, second), (second, first), ()):
        event = TodoSnapshotEvent(conversation_id=conversation_id, items=items)
        assert to_wire(event) is event
        payload = wire_event_adapter.dump_json(event, warnings=False)
        assert wire_event_adapter.validate_json(payload) == event
        assert event.event_kind == "todo_snapshot"
        assert event.checklist_id is None
        assert event.items == items
        assert all(item.ref is None for item in event.items)


def test_task_ids_are_local_to_a_conversation_and_checklist() -> None:
    task = TodoEntry(ref="1", content="Build", status="pending")
    conversation_id = uuid7()
    for owner, checklist in (
        (conversation_id, "a"),
        (conversation_id, "b"),
        (uuid7(), "a"),
    ):
        event = TodoSnapshotEvent(
            conversation_id=owner, checklist_id=checklist, items=(task,)
        )
        payload = wire_event_adapter.dump_json(event, warnings=False)
        assert wire_event_adapter.validate_json(payload) == event
        assert event.key.conversation_id == owner
        assert event.key.checklist_id == checklist
        assert wire_event_adapter.dump_python(
            TodoSnapshotEvent(conversation_id=owner, checklist_id=checklist, items=()),
            mode="json",
            warnings=False,
        ) == {
            "event_kind": "todo_snapshot",
            "conversation_id": str(owner),
            "checklist_id": checklist,
            "items": [],
        }


def test_duplicate_provider_task_ids_are_ambiguous() -> None:
    task = TodoEntry(ref="1", content="Build", status="pending")
    with pytest.raises(ValidationError, match="unique"):
        TodoSnapshotEvent(conversation_id=uuid7(), items=(task, task))
