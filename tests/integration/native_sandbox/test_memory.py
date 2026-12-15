"""Real native CLIs can read their owner's memory without sharing another owner's."""

from dataclasses import replace
from shlex import quote

import pytest
from uuid_utils.compat import uuid7

from octomate.types.json import JsonObject
from tests.integration.native_sandbox.matrix import NativeCall, SandboxTree, ToolOutcome
from tests.integration.native_sandbox.provider import ProviderRequest, ScriptedProvider


@pytest.mark.parametrize(
    ("native_harness", "memory_directory"),
    [("claude", ".claude/memory"), ("codex", ".codex/memories")],
    indirect=["native_harness"],
)
async def test_native_memory_reads_stay_in_the_owner_volume(
    native_call: NativeCall,
    sandbox_tree: SandboxTree,
    memory_directory: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    respond = ScriptedProvider.events
    requests: list[str] = []

    def sandboxed_response(
        provider: ScriptedProvider, request: ProviderRequest
    ) -> list[JsonObject]:
        requests.append(request.model_dump_json())
        provider.arguments.pop("dangerouslyDisableSandbox", None)
        if (
            provider.api == "responses"
            and "Execute the synthetic probe once." not in requests[-1]
        ):
            return respond(replace(provider, outcome=ToolOutcome("done")), request)
        return respond(provider, request)

    monkeypatch.setattr(ScriptedProvider, "events", sandboxed_response)
    (owner_root,) = (sandbox_tree.workspace.parent / "runs" / "volumes").iterdir()
    memory = owner_root / "profiles/native" / memory_directory / "MEMORY.md"
    other = (
        owner_root.parent
        / str(uuid7())
        / "profiles/native"
        / memory_directory
        / "MEMORY.md"
    )
    memory.parent.mkdir(parents=True, exist_ok=True)
    other.parent.mkdir(parents=True)
    memory.write_text("OWNER_MEMORY_VISIBLE")
    other.write_text("OTHER_OWNER_MEMORY")
    if memory_directory == ".codex/memories":
        (memory.parent.parent / "config.toml").write_text('[memories]\nversion="v1"\n')
        (memory.parent / "memory_summary.md").write_text("OWNER_MEMORY_VISIBLE")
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
    if memory_directory == ".claude/memory":
        written = await native_call(
            "shell",
            f"printf UPDATED_MEMORY > {quote(str(memory))}; cat {quote(str(memory))}",
        )
        assert "UPDATED_MEMORY" in written.text, written.text
        assert memory.read_text() == "UPDATED_MEMORY"
