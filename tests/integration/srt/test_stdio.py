"""Real SRT processes carry scripted harness protocols; no provider calls."""

import asyncio
import json
import os
from pathlib import PurePosixPath

import anyio
import pytest
from claude_agent_sdk import (
    ClaudeAgentOptions,
    PermissionMode,
    PermissionResultAllow,
    ToolPermissionContext,
)

from octomate.config.agents.claude import CLAUDE_CREDENTIALS
from octomate.habitat.srt import SrtHabitat
from octomate.types.json import JsonObject
from tentacles.claude.adapter import ClaudeRunAccumulator
from tentacles.claude.transport import HabitatTransport, workspace
from tests.habitat.agents.test_claude import options as options

pytestmark = pytest.mark.timeout(60)


@pytest.mark.parametrize("mode", ["default", "plan"])
@pytest.mark.parametrize("use_login", [True, False], ids=["login", "named-key"])
async def test_claude_memory_reads_and_writes_inside_srt(
    habitat: SrtHabitat, mode: PermissionMode, use_login: bool
) -> None:
    work = habitat.host_path / "projects" / "work"
    habitat.mounts["home"] = PurePosixPath(habitat.host_home)
    habitat.protected_paths = frozenset({PurePosixPath(CLAUDE_CREDENTIALS)})
    credential = habitat.host_home / CLAUDE_CREDENTIALS
    config = credential.parent
    memory = config / "memory"
    work.mkdir(parents=True)
    memory.mkdir(parents=True)
    credential.write_text("synthetic-login")
    note = memory / "MEMORY.md"
    note.write_text("Persistent notes")
    options = ClaudeAgentOptions(
        cwd=str(work),
        cli_path="/usr/bin/true",
        env={"CLAUDE_CONFIG_DIR": str(config)},
        permission_mode=mode,
    )
    async with workspace(habitat, options, use_login=use_login) as (scoped, _):
        login = await scoped.run(["/bin/cat", str(credential)], workdir=str(work))
        assert (login.exit_code == 0) is use_login
        assert login.stdout == ("synthetic-login" if use_login else "")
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
