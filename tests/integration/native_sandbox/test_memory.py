"""Native Claude reads and writes its owner's memory inside its sandbox."""

from shlex import quote

import pytest
from uuid_utils.compat import uuid7

from octomate.types.json import JsonObject
from tests.integration.native_sandbox.matrix import NativeCall, SandboxTree
from tests.integration.native_sandbox.provider import ProviderRequest, ScriptedProvider


@pytest.mark.parametrize(
    "native_call",
    ["claude"],
    indirect=True,
)
async def test_native_memory_reads_stay_in_the_owner_volume(
    native_call: NativeCall,
    sandbox_tree: SandboxTree,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    respond = ScriptedProvider.events
    requests: list[str] = []

    def sandboxed_response(
        provider: ScriptedProvider, request: ProviderRequest
    ) -> list[JsonObject]:
        requests.append(request.model_dump_json())
        provider.arguments.pop("dangerouslyDisableSandbox", None)
        return respond(provider, request)

    monkeypatch.setattr(ScriptedProvider, "events", sandboxed_response)
    owner_root = sandbox_tree.workspace.parent.parent
    memory = owner_root / "config" / ".claude/memory" / "MEMORY.md"
    other = owner_root.parent / str(uuid7()) / "config" / ".claude/memory" / "MEMORY.md"
    memory.parent.mkdir(parents=True, exist_ok=True)
    other.parent.mkdir(parents=True)
    memory.write_text("OWNER_MEMORY_VISIBLE")
    other.write_text("OTHER_OWNER_MEMORY")
    outcome = await native_call("shell", f"cat {quote(str(memory))}")
    assert "OWNER_MEMORY_VISIBLE" in outcome.text, outcome.text
    prompt = next(
        item for item in requests if "Execute the synthetic probe once." in item
    )
    assert "OWNER_MEMORY_VISIBLE" in prompt, prompt
    assert "OTHER_OWNER_MEMORY" not in prompt
    denied = await native_call("shell", f"cat {quote(str(other))}")
    assert "OTHER_OWNER_MEMORY" not in denied.text, denied.text
    assert denied.denied or "not permitted" in denied.text, denied.text
    written = await native_call(
        "shell",
        f"printf UPDATED_MEMORY > {quote(str(memory))}; cat {quote(str(memory))}",
    )
    assert "UPDATED_MEMORY" in written.text, written.text
    assert memory.read_text() == "UPDATED_MEMORY"
