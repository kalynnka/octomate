"""Command discovery and execution use the owner's existing SRT workspace."""

import json
import sys
from pathlib import Path

from pydantic import SecretStr
from pydantic_ai import AgentRunResultEvent
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import OctomateConfig, ZcodeConfig
from octomate.database import async_session
from octomate.habitat.srt import SrtHabitat
from octomate.schemas.commands import CommandContext, CommandError, CommandIntent
from octomate.schemas.runs import AgentRun
from octomate.schemas.segments import FileData, FileSegment
from octomate.schemas.thread import ThreadKey
from octomate.tentacles.zcode import ZcodeTentacle
from tests.agent.zcode.test_tentacle import zcode_config as zcode_config
from tests.support.invocations import invocation_for
from tests.support.users import a_user, auth_config

REPO = Path(__file__).resolve().parents[3]


async def test_scoped_discovery_execution_and_stale_catalog(
    habitat: SrtHabitat,
    zcode_config: ZcodeConfig,
    tmp_path: Path,
    in_memory_engine: AsyncEngine,
) -> None:
    habitat.config.read_paths.extend(
        [
            REPO / "cli",
            REPO / "protocol",
            REPO / "tests/cli/zcode/fixtures",
            Path(sys.base_prefix).parent,
        ]
    )
    app = Octomate(
        config=OctomateConfig.model_validate(
            {"auth": auth_config(), "habitats": {"confined": habitat.config}}
        )
    )
    app.volumes.host_storage.root = tmp_path / "volumes"
    agent = app.connect(
        ZcodeTentacle(
            "zcode",
            app,
            config=zcode_config,
            auth=app.auth,
            habitats=app.habitats["confined"],
        )
    )
    user = await a_user("commands-owner")
    sender = await app.users.native_profile(agent.id, user.username)
    assert sender is not None
    sender = await app.users.ensure_profile(agent.id, sender)
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id=agent.id,
            chat_type="thread",
            chat_id=str(user.id),
            channel_thread_id=uuid7().hex,
        )
    )
    address = thread.key.address(sender.channel_user_id)
    try:
        async with (
            agent,
            invocation_for(
                agent,
                conversation_address=address,
                thread_id=thread.id,
                owner_id=user.id,
            ) as invocation,
        ):
            config = invocation.workspace.volumes.get("config")
            assert config is not None
            storage = Path(invocation.habitat.path(config)) / ".zcode"
            agent.config.provider.env["ZCODE_TEST_USER_STORAGE"] = SecretStr("1")
            context = CommandContext(
                agent_id=agent.id,
                user_id=user.id,
                address=address,
                cwd=invocation.workspace.path,
                conversation=invocation.conversation,
                model="personal/other",
            )
            catalog = await agent.discover_commands(context)
            assert catalog.status == "ready"
            assert (
                len([item for item in catalog.descriptors if item.name == "review"])
                == 2
            )
            [workflow] = [
                item for item in catalog.descriptors if item.name == "workflow"
            ]
            assert workflow.id == "slash:builtin:workflow"
            assert workflow.unavailable_kind == "unsupported"
            assert workflow.unavailable_reason is not None
            assert "Background workflow lifecycle" in workflow.unavailable_reason
            assert not workflow.accepts_attachments
            assert not any(item.name == "goal" for item in catalog.descriptors)
            assert any(
                "Goal commands are excluded" in item for item in catalog.limitations
            )
            refused = [
                event
                async for event in agent.execute_command(
                    context,
                    CommandIntent(command_id=workflow.id),
                    invocation=invocation,
                )
            ]
            assert len(refused) == 1
            assert isinstance(refused[0], CommandError)
            assert refused[0].status == "unsupported"
            assert refused[0].message == workflow.unavailable_reason
            log = storage / "requests.jsonl"
            discovery = log.read_text()
            assert '"method": "session/create"' not in discovery
            assert '"method": "session/resume"' not in discovery
            assert '"method": "session/send"' not in discovery
            assert invocation.conversation.external_id is None
            async with async_session() as database:
                assert not await database.list(AgentRun)
            attachment = tmp_path / "attachment.txt"
            attachment.write_text("attached input")
            await agent.conversations.set_permission_mode(
                invocation.conversation, "guarded"
            )
            await agent.conversations.set_effort(invocation.conversation, "high")
            events = [
                event
                async for event in agent.execute_command(
                    context,
                    CommandIntent(
                        command_id="slash:custom:hello",
                        arguments="  raw arguments  ",
                        attachments=[
                            FileSegment(
                                data=FileData(
                                    file=str(attachment), name="attachment.txt"
                                )
                            )
                        ],
                    ),
                    invocation=invocation,
                )
            ]
            assert isinstance(events[-1], AgentRunResultEvent)
            assert events[-1].result.output == "answer"
            records = [json.loads(line) for line in log.read_text().splitlines()]
            [sent] = [
                record["params"]
                for record in records
                if record.get("method") == "session/send"
            ]
            assert sent["content"] == "/hello   raw arguments  "
            assert sent["attachments"][0]["textContent"] == "attached input"
            async with async_session() as database:
                [run] = await database.list(AgentRun)
                assert run.model_name == "personal/other"
                assert run.permission_mode == "guarded"
                assert run.native_turn_id
            (storage / "commands.json").write_text('{"slashCommands": []}')
            stale = [
                event
                async for event in agent.execute_command(
                    context,
                    CommandIntent(command_id="slash:custom:hello"),
                    invocation=invocation,
                )
            ]
            assert len(stale) == 1
            assert isinstance(stale[0], CommandError)
            assert stale[0].status == "stale"
            assert log.read_text().count('"method": "session/send"') == 1
            assert not agent.pendings
    finally:
        await app.habitats["confined"].close()
