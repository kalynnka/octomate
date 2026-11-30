"""Production-serialized lifecycle messages for the console's browser tests."""

import json

from octomate_protocol.config import HabitatType
from pydantic import TypeAdapter
from uuid_utils.compat import uuid7

from octomate.events import HabitatEvent, HabitatFailedEvent, HabitatProgressEvent
from octomate.habitats import HabitatStatus

owner_id = uuid7()
thread_id = uuid7()
invocation_id = uuid7()
events: list[HabitatEvent] = []
statuses: list[HabitatStatus] = []
for name, kind, provider in (
    ("native", HabitatType.native, "native"),
    ("workspace", HabitatType.workspace, "srt"),
    ("sandbox", HabitatType.hosted, "sbx"),
    ("research", HabitatType.hosted, "sbx"),
):
    statuses.append(
        HabitatStatus.model_validate(
            {
                "name": name,
                "type": kind,
                "provider": provider,
                "event": None,
            }
        )
    )
for status in statuses[1:]:
    for sequence, phase in enumerate(
        ("preparing", "starting", "ready", "stopping", "stopped", "failed"), start=1
    ):
        identity = {
            "user_id": owner_id,
            "habitat": f"{status.provider}-{status.name}-{owner_id.hex}",
            "name": status.name,
            "sequence": sequence,
            "thread_id": thread_id,
            "invocation_id": invocation_id,
        }
        event = (
            HabitatFailedEvent.model_validate(
                {**identity, "message": "Habitat startup failed; contact the operator."}
            )
            if phase == "failed"
            else HabitatProgressEvent.model_validate({**identity, "phase": phase})
        )
        events.append(event)
status_adapter = TypeAdapter(list[HabitatStatus])
event_adapter = TypeAdapter(list[HabitatEvent])

if __name__ == "__main__":
    print(
        json.dumps(
            {
                "snapshot": status_adapter.dump_python(statuses, mode="json"),
                "events": event_adapter.dump_python(events, mode="json"),
            }
        )
    )
