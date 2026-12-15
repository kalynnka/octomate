"""Core retains managed Claude transcripts over REH without an HTTP service."""

import os
from contextlib import AsyncExitStack

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate.habitat.reh.filesystem import RemoteFileSystem
from octomate.habitat.sbx import SbxHabitat
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.habitat import InvocationScope
from octomate.tentacles.claude import ClaudeTentacle
from tests.agent.claude.test_driven_transcript import (
    FIRST,
    SECOND,
    a_driven_turn,
    kept_bytes,
)
from tests.integration.sbx import remove_sandbox
from tests.support.invocations import invocation_for


@pytest.mark.timeout(300)
async def test_core_collects_claude_transcripts_before_releasing_the_invocation(
    in_memory_engine: AsyncEngine,
    sbx_cleanup: AsyncExitStack,
) -> None:
    image = os.environ.get("SBX_TEST_IMAGE")
    if not image:
        pytest.fail("Set SBX_TEST_IMAGE to the immutable SDK image reference")
    async with a_driven_turn(image=image) as (_, octomate, conversation, user):
        tentacle = octomate.tentacles["claude"]
        assert isinstance(tentacle, ClaudeTentacle)
        scope = InvocationScope(user_id=user.id, conversation_id=conversation.id)
        sandbox = octomate.habitats["native"].residence(scope).habitat
        assert isinstance(sandbox, SbxHabitat)
        sbx_cleanup.push_async_callback(remove_sandbox, sandbox)
        sbx_cleanup.push_async_callback(octomate.habitats["native"].close)
        address = ChannelAddress(
            channel_tentacle_id="im", chat_type="dm", chat_id="lu", user_id="lu"
        )
        previous = b""
        child_bytes = b""
        for turn in range(2):
            conversation = await octomate.conversations.get(conversation.id)
            async with (
                invocation_for(
                    tentacle,
                    conversation_address=address,
                    thread_id=conversation.thread_id,
                    conversation=conversation,
                    owner_id=user.id,
                ) as invocation,
                tentacle.run_stream_events(
                    "/context",
                    conversation_address=address,
                    invocation=invocation,
                    run_name="react",
                    interactive=False,
                ) as events,
            ):
                # /context runs locally in Claude; it makes no model request.
                async for _event in events:
                    pass
                home = invocation.home
                assert home is not None
                stored = await octomate.conversations.get(conversation.id)
                path = next(
                    (sandbox.host_home / ".claude" / "projects").glob(
                        f"*/{stored.external_id}.jsonl"
                    )
                )
                retained = await kept_bytes(octomate, conversation, user)
                assert retained == path.read_bytes()
                assert retained.startswith(previous)
                assert len(retained) > len(previous)
                previous = retained
                child_dir = (
                    home
                    / path.relative_to(sandbox.host_home).with_suffix("")
                    / "subagents"
                )
                await sandbox.control("exec", sandbox.id, "mkdir", "-p", str(child_dir))
                child_bytes += FIRST if turn == 0 else SECOND
                fs = RemoteFileSystem(await sandbox.rpc())
                await fs.write_file(
                    str(child_dir / "agent-proof.jsonl"),
                    child_bytes + b'{"partial":',
                    create=True,
                    overwrite=True,
                )
                assert stored.external_id is not None
                await tentacle.retain_transcripts(invocation, stored.external_id, [])
                [child] = await octomate.conversations.subagents(conversation.id)
                assert child.subagent_id == "proof"
                assert await kept_bytes(octomate, child, user) == child_bytes
                assert child.transcript_file_id != stored.transcript_file_id
                assert await kept_bytes(octomate, conversation, user) == retained
