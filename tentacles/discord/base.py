"""Discord channel tentacle.

Runs a discord.py Gateway client, hands messages to the ingest pipeline and
routes button and modal interactions through the component router.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from types import TracebackType
from typing import TYPE_CHECKING, ClassVar, Self

import discord
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyHttpUrl
from rich.style import Style

from octomate.config import DiscordChannelConfig
from octomate.oauth.flows import AuthorizationCodeFlow
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.oauth import DirectHttpOAuthCallbackTransport
from octomate.schemas.thread import ThreadMessage
from octomate.tentacles.channel import (
    ChannelSurfaces,
    ChannelTentacle,
    ThreadStrategy,
)
from octomate.tentacles.feelers.base import Feelers
from tentacles.discord.chromo import DiscordChromo
from tentacles.discord.feelers.actions import DiscordComponentRouter
from tentacles.discord.feelers.approvals import (
    DiscordApprovalButton,
    DiscordApprovalFeeler,
)
from tentacles.discord.feelers.artifacts import DiscordArtifactFeeler
from tentacles.discord.feelers.oauth import DiscordOAuthFeeler
from tentacles.discord.feelers.output import DiscordTimelineFeeler
from tentacles.discord.feelers.questions import (
    DiscordAskQuestionFeeler,
    DiscordQuestionAnswerButton,
    DiscordQuestionChoiceButton,
    DiscordQuestionNavButton,
    DiscordQuestionPicksSelect,
)
from tentacles.discord.feelers.status import DiscordStatusFeeler
from tentacles.discord.ink import DiscordInk
from tentacles.discord.oauth import DiscordOAuthConnector, DiscordTokenExchange
from tentacles.discord.schema import DiscordOutboundMessage

if TYPE_CHECKING:
    from octomate.base import Octomate
    from octomate.tentacles.agent import AgentDeps

logger = logging.getLogger(__name__)


class DiscordTentacle(ChannelTentacle[discord.Message, DiscordOutboundMessage]):
    """Discord channel: a long-lived Gateway connection translated into core
    events, its approval and question components resolved by the router."""

    config: DiscordChannelConfig  # ty: ignore[incompatible-mutable-override]

    brand_color: ClassVar[Style | None] = Style(color="#5865F2", bold=True)
    thread_strategy: ClassVar[ThreadStrategy] = "flat_thread"
    surfaces: ClassVar[ChannelSurfaces] = ChannelSurfaces(
        sub_thread=True, direct_message=True
    )
    client: discord.Client
    # Channel construction fixes these concrete types for its lifetime.
    # Use checker-independent ignores instead of duplicate attributes.
    ink: DiscordInk  # type: ignore  # noqa: PGH003
    chromo: DiscordChromo  # type: ignore  # noqa: PGH003
    gateway_task: asyncio.Task[None] | None
    ingest_tasks: set[asyncio.Task[None]]
    component_router: DiscordComponentRouter

    @property
    def log_names(self) -> tuple[str, ...]:
        return (*super().log_names, "discord")

    def __init__(
        self,
        id: str,
        octomate: Octomate,
        *,
        config: DiscordChannelConfig,
        managers: AgentDeps,
    ) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        self.client = discord.Client(intents=intents)
        self.ink = DiscordInk(self.client)
        self.chromo = DiscordChromo()
        super().__init__(
            id=id,
            octomate=octomate,
            managers=managers,
            ink=self.ink,
            chromo=self.chromo,
            config=config,
        )
        self.gateway_task = None
        self.ingest_tasks = set()
        approvals = DiscordApprovalFeeler(self.ink)
        ask_questions = DiscordAskQuestionFeeler(self.ink)
        oauth = DiscordOAuthFeeler(self.ink)
        self.feelers = Feelers(
            status=DiscordStatusFeeler(self.ink),
            markdown=self.feelers.markdown,
            artifacts=DiscordArtifactFeeler(
                artifacts=self.managers.artifacts,
                threads=self.managers.threads,
                users=self.managers.users,
                ink=self.ink,
            ),
            segments=self.feelers.segments,
            approvals=approvals,
            ask_questions=ask_questions,
            oauth=oauth,
            timeline=DiscordTimelineFeeler(
                ink=self.ink,
                chromo=self.chromo,
                stream_config=config.stream,
                ask_questions=ask_questions,
                approvals=approvals,
                oauth=oauth,
                deferred_actions=self.managers.deferred_actions,
                files=self.managers.files,
                workspaces=self.managers.workspaces,
            ),
        )
        self.component_router = DiscordComponentRouter(
            deferred_actions=self.managers.deferred_actions,
            nerves=self.managers.nerves,
            channel_tentacle_id=self.id,
        )
        self.component_router.bind(self.client)
        self.client.add_dynamic_items(
            DiscordApprovalButton,
            DiscordQuestionAnswerButton,
            DiscordQuestionChoiceButton,
            DiscordQuestionNavButton,
            DiscordQuestionPicksSelect,
        )
        self.client.event(self.on_message)
        if config.oauth is not None:
            if self.managers.oauth.callback_base_uri is None:
                raise ValueError("Discord OAuth requires oauth.callback_base_uri")
            self.managers.oauth.register(
                DiscordOAuthConnector(
                    id=id,
                    flows=[
                        AuthorizationCodeFlow(
                            tokens=DiscordTokenExchange(
                                authorization_endpoint=AnyHttpUrl(
                                    "https://discord.com/oauth2/authorize"
                                ),
                                token_endpoint=AnyHttpUrl(
                                    "https://discord.com/api/oauth2/token"
                                ),
                                client=OAuthClientInformationFull(
                                    client_id=config.oauth.client_id,
                                    client_secret=config.oauth.client_secret.get_secret_value(),
                                    token_endpoint_auth_method="client_secret_basic",
                                ),
                                scopes=["identify"],
                                httpx_client_factory=self.managers.oauth.httpx_client_factory,
                            ),
                            authorization_lifetime=self.managers.oauth.authorization_lifetime,
                        )
                    ],
                    callback_transport=DirectHttpOAuthCallbackTransport(
                        self.managers.oauth.callback_base_uri
                    ),
                )
            )

    async def __aenter__(self) -> Self:
        ready_task: asyncio.Task[None] | None = None
        try:
            assert isinstance(self.config, DiscordChannelConfig)
            await self.client.login(self.config.bot_token.get_secret_value())
            await super().__aenter__()
            logger.info("Channel %s: connecting Discord Gateway client", self.id)
            self.gateway_task = asyncio.create_task(
                self.client.connect(reconnect=True),
                name=f"discord:{self.id}",
            )
            ready_task = asyncio.create_task(
                self.client.wait_until_ready(),
                name=f"discord:{self.id}:ready",
            )
            done, _ = await asyncio.wait(
                {self.gateway_task, ready_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if self.gateway_task in done:
                await self.gateway_task
                raise RuntimeError("Discord Gateway stopped before becoming ready")
            await ready_task
            logger.info("Channel %s: Discord Gateway client is ready", self.id)
            return self
        except BaseException:
            if ready_task is not None:
                ready_task.cancel()
                await asyncio.gather(ready_task, return_exceptions=True)
            await self.close()
            raise

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close(exc_type, exc, traceback)

    async def close(
        self,
        exc_type: type[BaseException] | None = None,
        exc: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        await self.client.close()
        if self.gateway_task is not None:
            gateway_task = self.gateway_task
            self.gateway_task = None
            await asyncio.gather(gateway_task, return_exceptions=True)
        ingest_tasks = list(self.ingest_tasks)
        for task in ingest_tasks:
            task.cancel()
        if ingest_tasks:
            await asyncio.gather(*ingest_tasks, return_exceptions=True)
        self.ingest_tasks.clear()
        await super().__aexit__(exc_type, exc, traceback)

    async def on_message(self, message: discord.Message) -> None:
        client_user = self.client.user
        if (
            message.author.bot
            or message.webhook_id is not None
            or message.is_system()
            or (client_user is not None and message.author.id == client_user.id)
        ):
            return

        task = asyncio.create_task(
            self.ingest(message),
            name=f"discord:{self.id}:message:{message.id}",
        )
        self.ingest_tasks.add(task)

        def finish(completed: asyncio.Task[None]) -> None:
            self.ingest_tasks.discard(completed)
            if completed.cancelled():
                return
            error = completed.exception()
            if error is not None:
                logger.error(
                    "Channel %s: failed to handle Discord message",
                    self.id,
                    exc_info=(type(error), error, error.__traceback__),
                )

        task.add_done_callback(finish)

    def parent_address(self, address: ChannelAddress) -> ChannelAddress:
        parent = replace(address, channel_thread_id=None)
        if parent.chat_type == "thread":
            return replace(parent, chat_type="group")
        return parent

    async def start_thread(
        self,
        address: ChannelAddress,
        hint: str,
        *,
        root_message: ThreadMessage | None = None,
    ) -> ChannelAddress:
        if not self.accepts_sub_thread(address):
            raise ValueError(
                "Discord requires a server text or forum channel to create a thread."
            )
        thread_id = await self.ink.open_thread(
            address.chat_id,
            hint,
            user_id=address.user_id,
            private=not address.shared,
            root_message=root_message,
        )
        return replace(address, chat_type="thread", channel_thread_id=thread_id)

    def accepts_sub_thread(self, address: ChannelAddress) -> bool:
        return address.chat_type == "group" and super().accepts_sub_thread(address)

    async def start_sub_thread(
        self,
        address: ChannelAddress,
        hint_text: str,
    ) -> ChannelAddress:
        if address.chat_type != "group":
            return await super().start_sub_thread(address, hint_text)
        thread_id = await self.ink.open_thread(
            address.chat_id or address.user_id,
            hint_text,
            user_id=address.user_id,
            private=not address.shared,
        )
        return replace(address, chat_type="thread", channel_thread_id=thread_id)

    def is_shared(self, address: ChannelAddress) -> bool:
        """A private thread is read only by those in it; known from the client's
        cache, so one the bot no longer holds is taken for shared."""
        if address.channel_thread_id:
            thread = self.ink.client.get_channel(int(address.channel_thread_id))
            if (
                isinstance(thread, discord.Thread)
                and thread.type is discord.ChannelType.private_thread
            ):
                return False
        return super().is_shared(address)
