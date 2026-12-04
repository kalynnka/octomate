"""Real SRT processes carry scripted harness protocols; no provider calls."""

import asyncio
import json
import os

import anyio
import pytest
from claude_agent_sdk import (
    ClaudeAgentOptions,
    PermissionMode,
    PermissionResultAllow,
    ToolPermissionContext,
)

from octomate.habitat.srt import SrtHabitat
from octomate.tentacles.claude.adapter import ClaudeRunAccumulator
from octomate.tentacles.claude.transport import HabitatTransport, workspace
from octomate.types.json import JsonObject
from tests.habitat.agents.test_claude import options as options

pytestmark = pytest.mark.timeout(60)


@pytest.mark.parametrize("mode", ["default", "plan"])
async def test_claude_memory_reads_and_writes_inside_srt(
    habitat: SrtHabitat, mode: PermissionMode
) -> None:
    work = habitat.host_path / "work"
    config = habitat.host_path / "home" / ".claude"
    memory = config / "memory"
    work.mkdir()
    memory.mkdir(parents=True)
    note = memory / "MEMORY.md"
    note.write_text("Persistent notes")
    options = ClaudeAgentOptions(
        cwd=str(work),
        cli_path="/usr/bin/true",
        env={"CLAUDE_CONFIG_DIR": str(config)},
        permission_mode=mode,
    )
    async with workspace(habitat, options) as (scoped, _):
        read = await scoped.run(["/bin/cat", str(note)], workdir=str(work))
        assert read.exit_code == 0
        assert read.stdout == "Persistent notes"
        write = await scoped.run(
            ["/usr/bin/touch", str(memory / "new-note.md")], workdir=str(work)
        )
        assert write.exit_code == 0
    assert note.read_text() == "Persistent notes"
    assert (memory / "new-note.md").exists()


async def test_claude_controls_approval_and_turn_cleanup(
    habitat: SrtHabitat, options: ClaudeAgentOptions
) -> None:
    asked, answer = asyncio.Event(), asyncio.Event()

    async def approve(
        tool: str, arguments: JsonObject, context: ToolPermissionContext
    ) -> PermissionResultAllow:
        assert tool == "Bash"
        assert context.tool_use_id == "tool-1"
        asked.set()
        await answer.wait()
        return PermissionResultAllow(updated_input=arguments)

    options.can_use_tool = approve
    accumulator = ClaudeRunAccumulator()
    accumulator.begin("Run the tool")
    async with HabitatTransport.client(habitat, options) as client:
        assert await client.get_server_info() == {"commands": [], "models": []}
        await client.query("Run the tool")
        await asked.wait()
        await client.set_permission_mode("default")
        answer.set()
        async for message in client.receive_response():
            list(accumulator.consume(message))
        assert accumulator.result_text == "Approved"
    info = json.loads(
        (await anyio.Path(options.env["CLAUDE_TEST_LOG"]).read_text()).splitlines()[0]
    )
    with pytest.raises(ProcessLookupError):
        os.kill(info["pid"], 0)
    assert habitat.reh.client is not None
    assert habitat.reh.task is not None
    assert not habitat.reh.task.done()
