"""Live replay against a real Slack workspace (`pytest tests/trigger/test_slack.py`).

Each test replays a canonical scenario script through the real SlackTentacle
into the chat configured under `trigger.slack` in trigger.yaml; pass/fail only
checks that something was posted and no render failed — the human inspects the
rendering in Slack. Every test of one pytest run posts into the SAME thread:
a session fixture opens it with a fresh, visible header message in the DM
(slack streaming only works inside a thread, and a new root per run keeps the
replays at the bottom of the chat instead of buried in an old thread)."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import OctomateConfig, SlackChannelConfig
from octomate.schemas.artifacts import ArtifactOverview
from octomate.schemas.conversation import ChannelAddress
from tentacles.slack import SlackTentacle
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
    slack_card_payload,
    streamed_text,
    subagent_run,
)
from tests.trigger.conftest import TriggerTargets, run_banner

pytestmark = pytest.mark.trigger


@pytest.fixture(scope="session")
def slack_run_thread(
    live_config: OctomateConfig,
    trigger_targets: TriggerTargets,
) -> tuple[SlackTentacle, ChannelAddress]:
    """One tentacle and one freshly opened thread, shared by the whole run."""
    config = live_config.tentacles.get("slack")
    if (
        not isinstance(config, SlackChannelConfig)
        or not config.enabled
        or trigger_targets.slack is None
    ):
        pytest.skip(
            "slack channel/trigger target not configured in tentacles.yaml/trigger.yaml"
        )
    target = trigger_targets.slack
    host = Octomate(config=live_config)
    channel = SlackTentacle("slack", host, config=config, managers=host.managers)
    main_key = ChannelAddress(
        channel_tentacle_id="slack",
        chat_type=target.chat_type,
        chat_id=target.chat_id,
        user_id=target.user_id,
    )
    thread_ts = asyncio.run(
        channel.feelers.markdown.present(
            main_key,
            run_banner("replays follow in this thread."),
        )
    )
    if thread_ts is None:
        pytest.fail("could not open the slack run thread (no message ts returned)")
    address = ChannelAddress(
        channel_tentacle_id="slack",
        chat_type="thread",
        chat_id=target.chat_id,
        user_id=target.user_id,
        channel_thread_id=thread_ts,
    )
    return channel, address


@pytest.fixture
def slack_channel(
    slack_run_thread: tuple[SlackTentacle, ChannelAddress],
    in_memory_engine: AsyncEngine,
) -> tuple[SlackTentacle, ChannelAddress]:
    return slack_run_thread


async def test_slack_renders_artifact_card(
    artifact_overview: ArtifactOverview,
    slack_channel: tuple[SlackTentacle, ChannelAddress],
    caplog: pytest.LogCaptureFixture,
) -> None:
    channel, address = slack_channel

    with caplog.at_level("WARNING"):
        message_id = await channel.feelers.artifacts.send(address, artifact_overview)

    assert message_id is not None
    assert not [r for r in caplog.records if r.name.startswith("octomate")]


async def test_slack_renders_streamed_str_output(
    slack_channel: tuple[SlackTentacle, ChannelAddress],
    caplog: pytest.LogCaptureFixture,
) -> None:
    channel, address = slack_channel

    with caplog.at_level("WARNING"):
        message_id = await drive(
            channel,
            address,
            play(streamed_text("String ", "output from the octomate test suite.")),
        )

    assert message_id is not None
    # drive_timeline swallows render errors and keeps draining; surface them here.
    assert "timeline render failed" not in caplog.text


async def test_slack_renders_streamed_segments_showcase(
    slack_channel: tuple[SlackTentacle, ChannelAddress],
    scenario_image: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    channel, address = slack_channel

    with caplog.at_level("WARNING"):
        message_id = await drive(
            channel,
            address,
            play(
                showcase(
                    image_file=scenario_image,
                    card_payload=slack_card_payload(),
                )
            ),
        )

    assert message_id is not None
    assert "timeline render failed" not in caplog.text


async def test_slack_renders_action_batch(
    slack_channel: tuple[SlackTentacle, ChannelAddress],
    caplog: pytest.LogCaptureFixture,
) -> None:
    channel, address = slack_channel
    # The slack buttons serialize the batch id into their state; the scenario
    # actions need real ids (on a live run the action manager sets them).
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
async def test_slack_renders_scripted_card_updates(
    slack_channel: tuple[SlackTentacle, ChannelAddress],
    scenario: CardUpdateScenario,
    caplog: pytest.LogCaptureFixture,
) -> None:
    channel, address = slack_channel
    with caplog.at_level("WARNING"):
        batch = await replay_card_updates(channel, address, scenario)

    assert batch.status == ("expired" if scenario == "expired" else "resolved")
    assert not [r for r in caplog.records if r.name.startswith("octomate")]


async def test_slack_renders_recorded_question_batch(
    slack_channel: tuple[SlackTentacle, ChannelAddress],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The batch a real run asked: checkboxes for the multi-select question, then
    radio buttons for the single pick."""
    channel, address = slack_channel
    batch_id = uuid7()
    script = action_batch(
        batch_id=str(batch_id),
        questions=recorded_questions(batch_id),
        approvals=[],
    )

    with caplog.at_level("WARNING"):
        await drive(channel, address, play(script))

    # A card Slack refuses is only logged, so any warning fails the replay.
    assert not [r for r in caplog.records if r.name.startswith("octomate")]


async def test_slack_renders_mid_run_notice(
    slack_channel: tuple[SlackTentacle, ChannelAddress],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The run notices the user mid-way: a fresh timeline opens below the
    notice while the in-flight tool still closes out the previous one."""
    channel, address = slack_channel

    with caplog.at_level("WARNING"):
        message_id = await drive(channel, address, play(mid_run_notice(), delay=0.05))

    assert message_id is not None
    assert "timeline render failed" not in caplog.text


async def test_slack_renders_timeline(
    slack_channel: tuple[SlackTentacle, ChannelAddress],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The full timeline example: thinking + several github_/linear_ tool calls
    fold into plan blocks, and the agent's one-line notes between them post as
    their own messages, alternating plan → message → plan → … → final reply.
    The delay lets the human watch tasks fold and messages land live."""
    channel, address = slack_channel

    with caplog.at_level("WARNING"):
        message_id = await drive(channel, address, play(agent_run(), delay=0.05))

    assert message_id is not None
    assert "timeline render failed" not in caplog.text


async def test_slack_renders_subagent_timelines(
    slack_channel: tuple[SlackTentacle, ChannelAddress],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Two parallel commissions open sibling streams and fold their reports without
    adding commission rows to the parent plan stream."""
    channel, address = slack_channel

    with caplog.at_level("WARNING"):
        message_id = await drive(channel, address, play(subagent_run(), delay=0.05))

    assert message_id is not None
    assert "timeline render failed" not in caplog.text
    assert "Subagent timeline" not in caplog.text
