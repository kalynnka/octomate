"""Live replay against a real Lark app (`pytest tests/trigger/test_lark.py`).

Each test replays a canonical scenario script through the real LarkTentacle
into the chat configured under `trigger.lark` in trigger.yaml; pass/fail only
checks that something was posted and no render failed — the human inspects the
rendering in Lark. Every test of one pytest run replies under the SAME root:
a session fixture posts a fresh, visible run notice and threads the replays
on its message id."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import LarkChannelConfig, OctomateConfig
from octomate.schemas.artifacts import ArtifactOverview
from octomate.schemas.conversation import ChannelAddress
from tentacles.lark import LarkTentacle
from tests.support.channels import drive
from tests.support.deferred import CardUpdateScenario, replay_card_updates
from tests.support.scenarios import (
    action_batch,
    agent_run,
    batch_actions,
    mid_run_notice,
    play,
    recorded_questions,
    showcase,
    streamed_text,
    subagent_run,
)
from tests.trigger.conftest import TriggerTargets, run_banner

pytestmark = pytest.mark.trigger


@pytest.fixture(scope="session")
def lark_run_thread(
    live_config: OctomateConfig,
    trigger_targets: TriggerTargets,
) -> tuple[LarkTentacle, ChannelAddress]:
    """One tentacle and one run-notice root message, shared by the whole run."""
    config = live_config.tentacles.get("lark")
    if (
        not isinstance(config, LarkChannelConfig)
        or not config.enabled
        or trigger_targets.lark is None
    ):
        pytest.skip(
            "lark channel/trigger target not configured in tentacles.yaml/trigger.yaml"
        )
    target = trigger_targets.lark
    host = Octomate(config=live_config)
    channel = LarkTentacle("lark", host, config=config, managers=host.managers)
    main_key = ChannelAddress(
        channel_tentacle_id="lark",
        chat_type=target.chat_type,
        chat_id=target.chat_id,
        user_id=target.user_id,
    )
    address = asyncio.run(
        channel.start_sub_thread(
            main_key,
            run_banner("replays follow in this thread."),
        )
    )
    if address.chat_type != "thread" or not address.channel_thread_id:
        pytest.fail("could not create the lark replay thread")
    return channel, address


@pytest.fixture
def lark_channel(
    lark_run_thread: tuple[LarkTentacle, ChannelAddress],
    in_memory_engine: AsyncEngine,
) -> tuple[LarkTentacle, ChannelAddress]:
    return lark_run_thread


async def test_lark_renders_artifact_card(
    artifact_overview: ArtifactOverview,
    lark_channel: tuple[LarkTentacle, ChannelAddress],
    caplog: pytest.LogCaptureFixture,
) -> None:
    channel, address = lark_channel

    with caplog.at_level("WARNING"):
        message_id = await channel.feelers.artifacts.send(address, artifact_overview)

    assert message_id is not None
    assert not [r for r in caplog.records if r.name.startswith("octomate")]


async def test_lark_renders_streamed_str_output(
    lark_channel: tuple[LarkTentacle, ChannelAddress],
    caplog: pytest.LogCaptureFixture,
) -> None:
    channel, address = lark_channel

    with caplog.at_level("WARNING"):
        message_id = await drive(
            channel,
            address,
            play(streamed_text("String ", "output from the octomate test suite.")),
        )

    assert message_id is not None
    # drive_timeline swallows render errors and keeps draining; surface them here.
    assert "timeline render failed" not in caplog.text


async def test_lark_renders_streamed_segments_showcase(
    lark_channel: tuple[LarkTentacle, ChannelAddress],
    scenario_image: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    channel, address = lark_channel

    with caplog.at_level("WARNING"):
        message_id = await drive(
            channel, address, play(showcase(image_file=scenario_image))
        )

    assert message_id is not None
    assert "timeline render failed" not in caplog.text


async def test_lark_renders_action_batch(
    lark_channel: tuple[LarkTentacle, ChannelAddress],
    caplog: pytest.LogCaptureFixture,
) -> None:
    channel, address = lark_channel
    # The lark card buttons serialize the batch id into their state; the
    # scenario actions need real ids (on a live run the action manager sets them).
    batch_id = uuid7()
    question, approval = batch_actions()
    script = action_batch(
        batch_id=str(batch_id),
        questions=[question.model_copy(update={"batch_id": batch_id})],
        approvals=[approval.model_copy(update={"batch_id": batch_id})],
    )

    with caplog.at_level("WARNING"):
        # The batch is never answered: the run simply stays suspended.
        await drive(channel, address, play(script))

    assert "timeline render failed" not in caplog.text


@pytest.mark.parametrize("scenario", ["answered", "corrected", "expired"])
async def test_lark_renders_scripted_card_updates(
    lark_channel: tuple[LarkTentacle, ChannelAddress],
    scenario: CardUpdateScenario,
    caplog: pytest.LogCaptureFixture,
) -> None:
    channel, address = lark_channel
    with caplog.at_level("WARNING"):
        batch = await replay_card_updates(channel, address, scenario)

    assert batch.status == ("expired" if scenario == "expired" else "resolved")
    assert not [r for r in caplog.records if r.name.startswith("octomate")]


async def test_lark_renders_recorded_question_batch(
    lark_channel: tuple[LarkTentacle, ChannelAddress],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The batch a real run asked, on one card: a multi-select dropdown, then a
    single-pick dropdown, and one Submit."""
    channel, address = lark_channel
    batch_id = uuid7()
    script = action_batch(
        batch_id=str(batch_id),
        questions=recorded_questions(batch_id),
        approvals=[],
    )

    with caplog.at_level("WARNING"):
        await drive(channel, address, play(script))

    # A card Lark refuses is only logged, so any warning fails the replay.
    assert not [r for r in caplog.records if r.name.startswith("octomate")]


async def test_lark_renders_mid_run_notice(
    lark_channel: tuple[LarkTentacle, ChannelAddress],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The run notices the user mid-way: a fresh timeline opens below the
    notice while the in-flight tool still closes out the previous one."""
    channel, address = lark_channel

    with caplog.at_level("WARNING"):
        message_id = await drive(channel, address, play(mid_run_notice(), delay=0.2))

    assert message_id is not None
    assert "timeline render failed" not in caplog.text


async def test_lark_renders_timeline(
    lark_channel: tuple[LarkTentacle, ChannelAddress],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The full timeline example: thinking + several github_/linear_ tool calls
    each post as their own card and fold into collapsible panels, with the
    agent's one-line notes between them streaming as answer cards."""
    channel, address = lark_channel

    with caplog.at_level("WARNING"):
        message_id = await drive(channel, address, play(agent_run(), delay=0.2))

    assert message_id is not None
    assert "timeline render failed" not in caplog.text


async def test_lark_renders_subagent_timelines(
    lark_channel: tuple[LarkTentacle, ChannelAddress],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Two parallel commissions open sibling cards and fold their reports without
    adding commission rows to the parent timeline."""
    channel, address = lark_channel

    with caplog.at_level("WARNING"):
        message_id = await drive(channel, address, play(subagent_run(), delay=0.2))

    assert message_id is not None
    assert "timeline render failed" not in caplog.text
    assert "Subagent timeline" not in caplog.text
