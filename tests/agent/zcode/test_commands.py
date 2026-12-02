"""Direct controls and command discovery use the shared command boundary."""

from pathlib import Path

from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import OctomateConfig, ZcodeConfig
from octomate.schemas.commands import (
    CommandContext,
    CommandError,
    CommandIntent,
    CommandResult,
)
from octomate.schemas.conversation import ChannelAddress
from octomate.tentacles.zcode import ZcodeTentacle


async def test_empty_composer_offers_only_direct_status(tmp_path: Path) -> None:
    app = Octomate(
        config=OctomateConfig.model_validate(
            {"habitats": {"confined": {"provider": "srt"}}}
        )
    )
    agent = ZcodeTentacle(
        "zcode",
        app,
        config=ZcodeConfig(command="unavailable", habitat="confined"),
        auth=None,
        habitats=app.habitats["confined"],
    )
    context = CommandContext(
        agent_id="zcode",
        user_id=uuid7(),
        address=ChannelAddress("im", "dm", "chat", "user"),
        cwd=tmp_path / "not-created",
        conversation=None,
    )
    catalog = await agent.probe_commands(context)
    assert catalog.status == "ready"
    assert {descriptor.id for descriptor in catalog.descriptors} == {"control:status"}
    assert catalog.limitations
    [descriptor] = catalog.descriptors
    assert not agent.needs_invocation(descriptor)
    assert not descriptor.requires_conversation
    outcomes = [
        event
        async for event in agent.execute_command(
            context, CommandIntent(command_id="control:status"), invocation=None
        )
    ]
    assert len(outcomes) == 1
    assert isinstance(outcomes[0], CommandResult)
    assert "Plan is an independent" in str(outcomes[0].segments[0])
    assert not (tmp_path / "not-created").exists()
    assert not agent.habitats.residences


async def test_unknown_command_is_not_a_prompt(tmp_path: Path) -> None:
    app = Octomate(
        config=OctomateConfig.model_validate(
            {"habitats": {"confined": {"provider": "srt"}}}
        )
    )
    agent = ZcodeTentacle(
        "zcode",
        app,
        config=ZcodeConfig(command="unavailable", habitat="confined"),
        auth=None,
        habitats=app.habitats["confined"],
    )
    context = CommandContext(
        agent_id="zcode",
        user_id=uuid7(),
        address=ChannelAddress("im", "dm", "chat", "user"),
        cwd=None,
        conversation=None,
    )
    outcomes = [
        event
        async for event in agent.execute_command(
            context,
            CommandIntent(command_id="unknown", arguments="never send"),
            invocation=None,
        )
    ]
    assert len(outcomes) == 1
    assert isinstance(outcomes[0], CommandError)
    assert outcomes[0].status == "stale"
    assert not agent.run_tasks
