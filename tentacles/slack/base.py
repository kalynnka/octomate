"""Slack channel tentacle.

Runs the Socket Mode connection, hands message events to the ingest pipeline and
resolves approval and question block actions into deferred-action responses.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from types import TracebackType
from typing import TYPE_CHECKING, ClassVar, Self

from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyHttpUrl, TypeAdapter, ValidationError
from rich.style import Style
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp, AsyncSay

from octomate.config import SlackChannelConfig
from octomate.nerve import AgentTopic
from octomate.oauth.flows import AuthorizationCodeFlow
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.oauth import DirectHttpOAuthCallbackTransport
from octomate.signals import DeferredActionBatchResponse
from octomate.tentacles.channel import (
    ChannelSurfaces,
    ChannelTentacle,
    DMStrategy,
    ThreadStrategy,
)
from octomate.tentacles.feelers.base import Feelers
from octomate.tentacles.feelers.output import DefaultSegmentsFeeler
from octomate.tentacles.mcp import OAuthMcpTentacle
from tentacles.slack.chromo import SlackChromo
from tentacles.slack.feelers.actions import SlackBlockAction
from tentacles.slack.feelers.approvals import (
    SlackApprovalFeeler,
)
from tentacles.slack.feelers.artifacts import SlackArtifactFeeler
from tentacles.slack.feelers.oauth import (
    SlackOAuthFeeler,
)
from tentacles.slack.feelers.output import SlackTimelineFeeler
from tentacles.slack.feelers.questions import (
    SlackAskQuestionFeeler,
    collect_answers,
)
from tentacles.slack.feelers.status import SlackStatusFeeler
from tentacles.slack.ink import SlackInk
from tentacles.slack.oauth import SlackOAuthConnector, SlackTokenExchange
from tentacles.slack.schema import (
    SlackApprovalActionBody,
    SlackMessageEvent,
    SlackOutboundMessage,
    SlackQuestionActionBody,
)

if TYPE_CHECKING:
    from octomate.base import Octomate
    from octomate.tentacles.agent import AgentDeps

logger = logging.getLogger(__name__)
SlackApprovalActionBodyAdapter = TypeAdapter(SlackApprovalActionBody)
SlackQuestionActionBodyAdapter = TypeAdapter(SlackQuestionActionBody)

IGNORED_SUBTYPES = frozenset(
    {
        # The root Slack writes when someone opens the assistant pane, in a workspace
        # still on it. It carries the thread's title, never the person's own words.
        "assistant_app_thread",
        "bot_message",
        "message_changed",
        "message_deleted",
        "channel_join",
        "channel_leave",
        "channel_topic",
        "channel_purpose",
    }
)


SLACK_MCP_INSTRUCTIONS = """\
## Slack

Slack's own tools, in the workspace the person linked, acting as them — never as
the bot, and from whichever channel the turn is on. They take Slack's own ids: a
channel id (`C…`, or a user id for their direct messages), a message `ts`, a user
id, a canvas id. Look up channels, users and messages with the names exposed
for this installation. Read only what the person can access. Do not post as
the person. Use the gateway's send tool to speak as the bot.
"""


class SlackTentacle(
    ChannelTentacle[SlackMessageEvent, SlackOutboundMessage],
    OAuthMcpTentacle,
):
    """Slack channel: a long-lived Socket Mode connection translated into core
    events, and when configured the OAuth-backed MCP offering Slack's own tools."""

    config: SlackChannelConfig  # ty: ignore[incompatible-mutable-override]

    brand_color: ClassVar[Style | None] = Style(color="#746576", bold=True)
    dm_strategy: ClassVar[DMStrategy] = "thread"
    thread_strategy: ClassVar[ThreadStrategy] = "flat_thread"
    surfaces: ClassVar[ChannelSurfaces] = ChannelSurfaces(
        sub_thread=True, direct_message=True
    )
    label = "Slack"
    upstream = "https://mcp.slack.com/mcp"
    instructions = SLACK_MCP_INSTRUCTIONS
    feelers: Feelers
    # Channel construction fixes these concrete types for its lifetime.
    # Use checker-independent ignores instead of duplicate attributes.
    ink: SlackInk  # type: ignore  # noqa: PGH003
    chromo: SlackChromo  # type: ignore  # noqa: PGH003

    @property
    def log_names(self) -> tuple[str, ...]:
        # The Slack SDKs log socket/connection activity under their own loggers.
        return (*super().log_names, "slack_bolt", "slack_sdk")

    def __init__(
        self,
        id: str,
        octomate: Octomate,
        *,
        config: SlackChannelConfig,
        managers: AgentDeps,
    ) -> None:
        ink = SlackInk(config.bot_token)
        chromo = SlackChromo()
        super().__init__(
            id=id,
            octomate=octomate,
            managers=managers,
            ink=ink,
            chromo=chromo,
            config=config,
        )
        self.app_id = config.app_id
        self.app = AsyncApp(token=config.bot_token.get_secret_value())
        self.app.event("message")(self.on_message)
        self.app.event("app_home_opened")(self.on_app_home_opened)
        self.app.action(SlackBlockAction.APPROVAL_APPROVE.value)(
            self.on_approval_action
        )
        self.app.action(SlackBlockAction.APPROVAL_DENY.value)(self.on_approval_action)
        self.app.action(SlackBlockAction.ASK_QUESTION_SUBMIT.value)(
            self.on_question_submit
        )
        # A url button still posts an interaction; ack it so Slack does not mark the
        # message as failed.
        self.app.action(SlackBlockAction.OAUTH_OPEN.value)(self.on_link_action)
        self.app.action(SlackBlockAction.ARTIFACT_OPEN.value)(self.on_link_action)
        self.app_token = config.app_token
        self.handler: AsyncSocketModeHandler | None = None
        # In-flight inbound turns. `on_message` runs the turn off the socket
        # listener (see there); the set keeps a strong reference so the task is
        # not garbage-collected mid-run.
        self.ingest_tasks: set[asyncio.Task[None]] = set()
        markdown_feeler = self.feelers.markdown
        approvals = SlackApprovalFeeler(self.ink)
        ask_questions = SlackAskQuestionFeeler(self.ink)
        oauth = SlackOAuthFeeler(self.ink)
        self.feelers = Feelers(
            markdown=markdown_feeler,
            status=SlackStatusFeeler(self.ink),
            artifacts=SlackArtifactFeeler(
                artifacts=self.managers.artifacts,
                threads=self.managers.threads,
                users=self.managers.users,
                ink=self.ink,
            ),
            timeline=SlackTimelineFeeler(
                ink=self.ink,
                chromo=self.chromo,
                ask_questions=ask_questions,
                approvals=approvals,
                oauth=oauth,
                deferred_actions=self.managers.deferred_actions,
                files=self.managers.files,
                workspaces=self.managers.workspaces,
                stream_config=config.stream,
            ),
            segments=DefaultSegmentsFeeler(ink=self.ink, chromo=self.chromo),
            approvals=approvals,
            ask_questions=ask_questions,
            oauth=oauth,
        )
        if config.oauth is not None:
            # One connector per workspace, named after this channel: a person's
            # Slack token is good for one workspace, and the app whose client it
            # is belongs to this one. Registering a direct-HTTP transport is also
            # what makes Octomate serve the start and callback routes.
            self.managers.oauth.register(
                SlackOAuthConnector(
                    id=id,
                    ink=ink,
                    mcp_url=AnyHttpUrl(self.upstream),
                    flows=[
                        AuthorizationCodeFlow(
                            tokens=SlackTokenExchange(
                                authorization_endpoint=AnyHttpUrl(
                                    "https://slack.com/oauth/v2_user/authorize"
                                ),
                                token_endpoint=AnyHttpUrl(
                                    "https://slack.com/api/oauth.v2.user.access"
                                ),
                                client=OAuthClientInformationFull(
                                    client_id=config.oauth.client_id,
                                    client_secret=config.oauth.client_secret.get_secret_value(),
                                    token_endpoint_auth_method="client_secret_post",
                                ),
                                scopes=list(config.oauth.scopes),
                                invalid_credentials_errors=[
                                    "invalid_grant",
                                    "invalid_client",
                                    "invalid_refresh_token",
                                    "invalid_client_id",
                                    "bad_client_secret",
                                ],
                                httpx_client_factory=self.managers.oauth.httpx_client_factory,
                            ),
                            authorization_lifetime=self.managers.oauth.authorization_lifetime,
                        )
                    ],
                    callback_transport=DirectHttpOAuthCallbackTransport(
                        config.oauth.callback_base_uri
                    ),
                )
            )

    async def __aenter__(self) -> Self:
        await super().__aenter__()
        logger.info("Channel %s: starting Slack Socket Mode client", self.id)
        self.handler = AsyncSocketModeHandler(
            self.app,
            self.app_token.get_secret_value(),
        )
        # start_async parks forever after connecting; the host still needs to
        # enter the remaining channels in its lifespan stack.
        await self.handler.connect_async()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self.handler:
            await self.handler.close_async()
            self.handler = None
        await super().__aexit__(exc_type, exc, traceback)

    @property
    def serving(self) -> bool:
        return self.config.mcp

    async def on_app_home_opened(self) -> None:
        """Accept navigation without starting a turn; Bolt auto-acks event listeners."""

    async def on_message(self, event: SlackMessageEvent, say: AsyncSay) -> None:
        subtype = event.get("subtype")
        if subtype in IGNORED_SUBTYPES:
            return
        if (
            event.get("bot_id")
            or event.get("user") == self.self_profile.channel_user_id
        ):
            return
        # Run the turn off the socket listener so bolt acks the envelope right
        # away. Awaiting `ingest` here would hold the ack until the whole run
        # finishes — and a turn parked on an approval would miss Slack's ~3s ack
        # window, making Slack re-deliver the event (duplicate runs). `ingest`
        # logs its own exceptions, so the task needs no result handling.
        task = asyncio.create_task(self.ingest(event))
        self.ingest_tasks.add(task)
        task.add_done_callback(self.ingest_tasks.discard)

    async def on_link_action(self, ack) -> None:
        """A url button opens the link client-side; Slack still expects the ack."""
        await ack()

    async def on_approval_action(self, ack, body: SlackApprovalActionBody) -> None:
        await ack()
        try:
            action_body = SlackApprovalActionBodyAdapter.validate_python(body)
        except ValidationError as error:
            logger.warning(
                "Channel %s: ignored invalid Slack approval action: %s",
                self.id,
                error.errors(
                    include_url=False,
                    include_context=False,
                    include_input=False,
                ),
            )
            return
        action = action_body["actions"][0]
        action_value = action_body["actions"][0]["value"]
        responder_id = action_body["user"]["id"]
        approved = action["action_id"] == SlackBlockAction.APPROVAL_APPROVE.value
        actions = action_value["approvals"]
        page = max(0, min(action_value["page"], len(actions) - 1))
        approved_action = actions[page]
        batch = await self.managers.deferred_actions.get_batch(
            action_value["batch_id"],
            channel_tentacle_id=self.id,
            user_id=action_body["user"]["id"],
        )
        self.managers.nerves.signals.dispatch(
            AgentTopic(batch.agent_tentacle_id),
            DeferredActionBatchResponse(
                batch_id=action_value["batch_id"],
                responder_id=responder_id,
                approvals={approved_action.id: approved},
            ),
        )

    async def on_question_submit(self, ack, body: SlackQuestionActionBody) -> None:
        await ack()
        try:
            action_body = SlackQuestionActionBodyAdapter.validate_python(body)
        except ValidationError as error:
            logger.warning(
                "Channel %s: ignored invalid Slack question action: %s",
                self.id,
                error.errors(
                    include_url=False,
                    include_context=False,
                    include_input=False,
                ),
            )
            return
        action_value = action_body["actions"][0]["value"]
        actions = action_value["questions"]
        answers = collect_answers(action_body["state"], actions)
        batch = await self.managers.deferred_actions.get_batch(
            action_value["batch_id"],
            channel_tentacle_id=self.id,
            user_id=action_body["user"]["id"],
        )
        self.managers.nerves.signals.dispatch(
            AgentTopic(batch.agent_tentacle_id),
            DeferredActionBatchResponse(
                batch_id=action_value["batch_id"],
                responder_id=action_body["user"]["id"],
                answers={action.id: answers.get(action.id, "") for action in actions},
            ),
        )

    async def open_dm(
        self, user_id: str, opener: str | None = None
    ) -> ChannelAddress | None:
        """Their direct messages here — as a thread inside them when a turn is moving
        in, and as the channel itself when a message is only being delivered.

        Slack renders a run by streaming, and `chat.startStream` takes a `thread_ts`
        that is not optional, so the channel root is somewhere this bot can post but
        never stream: a turn landing there dies on `invalid_thread_ts`. A Slack thread
        hangs off a message, and `opener` is the message — which is why a caller with
        nothing to say gets the root, where posting still works fine.

        Routing opens an inbound DM's task under its triggering message. Here,
        Octomate is opening the destination without an inbound message.
        """
        address = await super().open_dm(user_id, opener)
        if address is None or not opener:
            return address
        return await self.start_sub_thread(address, opener)

    def is_shared(self, address: ChannelAddress) -> bool:
        """Slack names a direct message `D…`, and a thread in one keeps that
        channel id."""
        return not address.chat_id.startswith("D")

    async def start_sub_thread(
        self,
        address: ChannelAddress,
        hint_text: str,
    ) -> ChannelAddress:
        message_id = await self.ink.send_message(
            address.chat_id or address.user_id,
            address.chat_type,
            [SlackOutboundMessage(text=hint_text, markdown_text=hint_text)],
            channel_thread_id=address.chat_id or address.user_id,
        )
        if message_id is None:
            return address
        return replace(address, chat_type="thread", channel_thread_id=message_id)
