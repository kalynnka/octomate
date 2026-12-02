"""Discord question wizard: a paged layout view with a modal for free-text answers."""

from __future__ import annotations

import asyncio
import re
import uuid
from typing import Literal, Self

import discord
from pydantic import UUID7

from octomate.events import (
    ActionBatchAnsweredEvent,
    ActionBatchUpdatedEvent,
)
from octomate.managers.deferred import DeferredActionManager
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.deferred import DeferredQuestion
from octomate.signals import QuestionAnswer
from octomate.telemetry import channel_logfire
from octomate.tentacles.discord.feelers.actions import (
    DiscordActionUnavailable,
    DiscordChoiceAnswer,
    DiscordComponentRouter,
)
from octomate.tentacles.discord.ink import DiscordInk
from octomate.tentacles.discord.schema import DiscordOutboundMessage
from octomate.tentacles.feelers.deferred import (
    QuestionFeeler,
    answer_text,
    closure_text,
    question_text,
)
from octomate.tentacles.feelers.output import IMMessageID

QUESTION_CHOICE_CUSTOM_ID_TEMPLATE = re.compile(
    r"om:q:c:(?P<batch>[0-9a-f]{32}):(?P<action>[0-9a-f]{32}):(?P<choice>\d+)"
)
QUESTION_PICKS_CUSTOM_ID_TEMPLATE = re.compile(
    r"om:q:p:(?P<batch>[0-9a-f]{32}):(?P<action>[0-9a-f]{32})"
)
QUESTION_ANSWER_CUSTOM_ID_TEMPLATE = re.compile(
    r"om:q:a:(?P<batch>[0-9a-f]{32}):(?P<action>[0-9a-f]{32})"
)
QUESTION_NAV_CUSTOM_ID_TEMPLATE = re.compile(
    r"om:q:n:(?P<batch>[0-9a-f]{32}):(?P<page>\d+):(?P<operation>[bns])"
)
QuestionNavOperation = Literal["back", "next", "submit"]


class DiscordQuestionChoiceButton(
    discord.ui.DynamicItem[discord.ui.Button[discord.ui.LayoutView]],
    template=QUESTION_CHOICE_CUSTOM_ID_TEMPLATE,
):
    """A persistent choice button; picking it records the answer and turns the page."""

    def __init__(
        self,
        batch_id: UUID7,
        action_id: UUID7,
        choice_index: int,
        label: str = "",
        *,
        selected: bool = False,
        disabled: bool = False,
    ) -> None:
        self.batch_id = batch_id
        self.action_id = action_id
        self.choice_index = choice_index
        super().__init__(
            discord.ui.Button(
                label=label[:80] or "Empty answer",
                style=(
                    discord.ButtonStyle.primary
                    if selected
                    else discord.ButtonStyle.secondary
                ),
                custom_id=f"om:q:c:{batch_id.hex}:{action_id.hex}:{choice_index}",
                disabled=disabled,
            )
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction[discord.Client],
        item: discord.ui.Item[discord.ui.View],
        match: re.Match[str],
        /,
    ) -> Self:
        if not isinstance(item, discord.ui.Button):
            raise TypeError("Discord question choice control is not a button")
        return cls(
            uuid.UUID(hex=match["batch"]),
            uuid.UUID(hex=match["action"]),
            int(match["choice"]),
            item.label or "",
            selected=item.style is discord.ButtonStyle.primary,
            disabled=item.disabled,
        )

    async def callback(
        self,
        interaction: discord.Interaction[discord.Client],
    ) -> None:
        await interaction.response.defer()
        router = DiscordComponentRouter.for_client(interaction.client)
        try:
            actions, answers = await router.save_question_answer(
                batch_id=self.batch_id,
                action_id=self.action_id,
                responder_id=str(interaction.user.id),
                answer=DiscordChoiceAnswer(index=self.choice_index),
            )
            page = next(
                index
                for index, action in enumerate(actions)
                if action.id == self.action_id
            )
            await edit_question_page(interaction, actions, answers, page + 1)
        except (DiscordActionUnavailable, PermissionError) as error:
            await interaction.followup.send(str(error), ephemeral=True)


class DiscordQuestionPicksSelect(
    discord.ui.DynamicItem[discord.ui.Select[discord.ui.LayoutView]],
    template=QUESTION_PICKS_CUSTOM_ID_TEMPLATE,
):
    """A persistent menu for a multi-select question; closing it records every
    pick, by index into the choices."""

    def __init__(
        self,
        batch_id: UUID7,
        action_id: UUID7,
        options: list[discord.SelectOption],
        *,
        disabled: bool = False,
    ) -> None:
        self.batch_id = batch_id
        self.action_id = action_id
        super().__init__(
            discord.ui.Select(
                custom_id=f"om:q:p:{batch_id.hex}:{action_id.hex}",
                placeholder="Pick any",
                max_values=len(options),
                options=options,
                disabled=disabled,
            )
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction[discord.Client],
        item: discord.ui.Item[discord.ui.View],
        match: re.Match[str],
        /,
    ) -> Self:
        if not isinstance(item, discord.ui.Select):
            raise TypeError("Discord question picks control is not a select menu")
        return cls(
            uuid.UUID(hex=match["batch"]),
            uuid.UUID(hex=match["action"]),
            item.options,
            disabled=item.disabled,
        )

    async def callback(
        self,
        interaction: discord.Interaction[discord.Client],
    ) -> None:
        await interaction.response.defer()
        router = DiscordComponentRouter.for_client(interaction.client)
        try:
            actions, answers = await router.save_question_answer(
                batch_id=self.batch_id,
                action_id=self.action_id,
                responder_id=str(interaction.user.id),
                answer=[
                    DiscordChoiceAnswer(index=int(pick)) for pick in self.item.values
                ],
            )
            page = next(
                index
                for index, action in enumerate(actions)
                if action.id == self.action_id
            )
            await edit_question_page(interaction, actions, answers, page)
        except (DiscordActionUnavailable, PermissionError) as error:
            await interaction.followup.send(str(error), ephemeral=True)


class DiscordQuestionAnswerButton(
    discord.ui.DynamicItem[discord.ui.Button[discord.ui.LayoutView]],
    template=QUESTION_ANSWER_CUSTOM_ID_TEMPLATE,
):
    """A persistent button that opens the free-text answer modal."""

    def __init__(
        self,
        batch_id: UUID7,
        action_id: UUID7,
        *,
        label: str = "Write an answer…",
        selected: bool = False,
        disabled: bool = False,
    ) -> None:
        self.batch_id = batch_id
        self.action_id = action_id
        super().__init__(
            discord.ui.Button(
                label=label,
                style=(
                    discord.ButtonStyle.primary
                    if selected
                    else discord.ButtonStyle.secondary
                ),
                custom_id=f"om:q:a:{batch_id.hex}:{action_id.hex}",
                disabled=disabled,
            )
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction[discord.Client],
        item: discord.ui.Item[discord.ui.View],
        match: re.Match[str],
        /,
    ) -> Self:
        if not isinstance(item, discord.ui.Button):
            raise TypeError("Discord question answer control is not a button")
        return cls(
            uuid.UUID(hex=match["batch"]),
            uuid.UUID(hex=match["action"]),
            label=item.label or "Write an answer…",
            selected=item.style is discord.ButtonStyle.primary,
            disabled=item.disabled,
        )

    async def callback(
        self,
        interaction: discord.Interaction[discord.Client],
    ) -> None:
        router = DiscordComponentRouter.for_client(interaction.client)
        try:
            actions, answers = await router.load_questions(
                self.batch_id, responder_id=str(interaction.user.id)
            )
        except (DiscordActionUnavailable, PermissionError) as error:
            await interaction.response.send_message(str(error), ephemeral=True)
            return
        action = next(
            (action for action in actions if action.id == self.action_id),
            None,
        )
        if action is None:
            await interaction.response.send_message(
                "This question does not belong to this request.",
                ephemeral=True,
            )
            return
        saved = answers.get(self.action_id)
        await interaction.response.send_modal(
            DiscordQuestionModal(
                self.batch_id,
                self.action_id,
                question=question_text(action),
                default=saved if isinstance(saved, str) else None,
            )
        )


class DiscordQuestionNavButton(
    discord.ui.DynamicItem[discord.ui.Button[discord.ui.LayoutView]],
    template=QUESTION_NAV_CUSTOM_ID_TEMPLATE,
):
    """A persistent Previous, Next or Submit button; Submit resolves the batch."""

    def __init__(
        self,
        batch_id: UUID7,
        page: int,
        operation: QuestionNavOperation,
        *,
        disabled: bool = False,
    ) -> None:
        self.batch_id = batch_id
        self.page = page
        self.operation = operation
        code = {"back": "b", "next": "n", "submit": "s"}[operation]
        super().__init__(
            discord.ui.Button(
                label={"back": "Previous", "next": "Next", "submit": "Submit"}[
                    operation
                ],
                style=(
                    discord.ButtonStyle.secondary
                    if operation == "back"
                    else discord.ButtonStyle.primary
                ),
                custom_id=f"om:q:n:{batch_id.hex}:{page}:{code}",
                disabled=disabled,
            )
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction[discord.Client],
        item: discord.ui.Item[discord.ui.View],
        match: re.Match[str],
        /,
    ) -> Self:
        if not isinstance(item, discord.ui.Button):
            raise TypeError("Discord question navigation control is not a button")
        match match["operation"]:
            case "b":
                operation: QuestionNavOperation = "back"
            case "n":
                operation = "next"
            case _:
                operation = "submit"
        return cls(
            uuid.UUID(hex=match["batch"]),
            int(match["page"]),
            operation,
            disabled=item.disabled,
        )

    async def callback(
        self,
        interaction: discord.Interaction[discord.Client],
    ) -> None:
        await interaction.response.defer()
        router = DiscordComponentRouter.for_client(interaction.client)
        try:
            if self.operation == "submit":
                await router.submit_questions(
                    batch_id=self.batch_id,
                    responder_id=str(interaction.user.id),
                )
                return
            actions, answers = await router.load_questions(
                self.batch_id, responder_id=str(interaction.user.id)
            )
            page = self.page - 1 if self.operation == "back" else self.page + 1
            await edit_question_page(interaction, actions, answers, page)
        except (DiscordActionUnavailable, PermissionError) as error:
            await interaction.followup.send(str(error), ephemeral=True)


class DiscordQuestionModal(discord.ui.Modal):
    """The free-text answer form for one question; submitting records the answer
    and redraws its page."""

    def __init__(
        self,
        batch_id: UUID7,
        action_id: UUID7,
        *,
        question: str,
        default: str | None = None,
    ) -> None:
        super().__init__(
            title="Answer question",
            custom_id=f"om:q:m:{batch_id.hex}:{action_id.hex}",
        )
        self.batch_id = batch_id
        self.action_id = action_id
        self.add_item(discord.ui.TextDisplay(f"**{question[:3996]}**"))
        self.answer = discord.ui.TextInput(
            custom_id="answer",
            style=discord.TextStyle.paragraph,
            placeholder="Type your answer",
            default=default,
            max_length=4000,
        )
        self.add_item(discord.ui.Label(text="Your answer", component=self.answer))

    async def on_submit(
        self,
        interaction: discord.Interaction[discord.Client],
        /,
    ) -> None:
        await interaction.response.defer()
        router = DiscordComponentRouter.for_client(interaction.client)
        try:
            actions, answers = await router.save_question_answer(
                batch_id=self.batch_id,
                action_id=self.action_id,
                responder_id=str(interaction.user.id),
                answer=self.answer.value,
            )
            page = next(
                index
                for index, action in enumerate(actions)
                if action.id == self.action_id
            )
            await edit_question_page(interaction, actions, answers, page)
        except (DiscordActionUnavailable, PermissionError) as error:
            await interaction.followup.send(str(error), ephemeral=True)


class DiscordAskQuestionFeeler(QuestionFeeler):
    """The wizard as one layout view: choice, answer and navigation buttons for
    the page shown."""

    def __init__(self, ink: DiscordInk) -> None:
        self.ink = ink

    @channel_logfire.instrument("discord.ask_questions.present", extract_args=False)
    async def present(
        self,
        address: ChannelAddress,
        actions: list[DeferredQuestion],
    ) -> dict[UUID7, IMMessageID | None]:
        if not actions:
            return {}
        actions = sorted(actions)
        chat_id = address.chat_id or address.user_id
        message_id = await self.ink.send_message(
            chat_id,
            address.chat_type,
            [
                DiscordOutboundMessage(
                    view=question_view(actions),
                )
            ],
            channel_thread_id=address.channel_thread_id or chat_id,
        )
        return {action.id: message_id for action in actions}

    async def settle(
        self,
        address: ChannelAddress,
        event: ActionBatchAnsweredEvent | ActionBatchUpdatedEvent,
        *,
        action_manager: DeferredActionManager,
    ) -> None:
        if isinstance(event, ActionBatchAnsweredEvent) and not event.answers:
            return
        batch = await action_manager.get_batch(uuid.UUID(event.batch_id))
        target = batch.target_address
        chat_id = target.chat_id or target.user_id
        channel_id = (
            (target.channel_thread_id or chat_id)
            if target.chat_type == "thread"
            else chat_id
        )
        message_ids = {
            action.platform_message_id
            for action in batch.questions
            if action.platform_message_id is not None
            and (
                isinstance(event, ActionBatchUpdatedEvent) or action.id in event.answers
            )
        }
        async with asyncio.TaskGroup() as tasks:
            for message_id in message_ids:
                actions = sorted(
                    action
                    for action in batch.questions
                    if action.platform_message_id == message_id
                )
                answers = {
                    action.id: action.result
                    for action in actions
                    if action.status == "answered"
                    and isinstance(action.result, str | list)
                }
                answered = [
                    action
                    for action in actions
                    if action.id in answers and batch.closed
                ]
                pending = [
                    action
                    for action in actions
                    if action.status in {"pending", "answered"} and not batch.closed
                ]
                view = discord.ui.LayoutView(timeout=None)
                if answered:
                    summary = question_summary_view(
                        question_summary_content(answered, answers)
                    )
                    view.add_item(summary.children[0])
                if pending:
                    pending_view = question_view(pending)
                    view.add_item(pending_view.children[0])
                elif batch.closed and any(
                    action.status != "answered" for action in actions
                ):
                    view.add_item(discord.ui.TextDisplay(closure_text(batch)))
                tasks.create_task(
                    self.ink.edit_message(channel_id, message_id, None, view=view)
                )


async def edit_question_page(
    interaction: discord.Interaction[discord.Client],
    actions: list[DeferredQuestion],
    answers: dict[UUID7, QuestionAnswer],
    page: int,
) -> None:
    await interaction.edit_original_response(
        content=None,
        view=question_view(actions, answers, page=page),
        allowed_mentions=discord.AllowedMentions.none(),
    )


def question_page_content(
    actions: list[DeferredQuestion],
    answers: dict[UUID7, QuestionAnswer] | None = None,
    *,
    page: int = 0,
) -> str:
    answers = answers or {}
    page = max(0, min(page, len(actions) - 1))
    action = actions[page]
    heading = (
        f"**Question {page + 1} of {len(actions)}**"
        if len(actions) > 1
        else "**Question**"
    )
    body = f"{heading}\n{question_text(action)[:1000]}"
    if hint := action.args.get("hint"):
        body = f"{body}\n\n*Hint: {hint[:400]}*"
    if error := action.args.get("error"):
        body = f"{body}\n\n**{error[:400]}**"
    if action.id in answers:
        answer_prefix = "\n\n**Answer:** "
        answer_limit = 2000 - len(body) - len(answer_prefix)
        answer = answer_text(answers[action.id])
        if len(answer) > answer_limit:
            answer = f"{answer[: answer_limit - 1]}…"
        body = f"{body}{answer_prefix}{answer}"
    return body


def question_view(
    actions: list[DeferredQuestion],
    answers: dict[UUID7, QuestionAnswer] | None = None,
    *,
    page: int = 0,
) -> discord.ui.LayoutView:
    answers = {
        action.id: action.result
        for action in actions
        if isinstance(action.result, str | list)
    } | (answers or {})
    page = max(0, min(page, len(actions) - 1))
    action = actions[page]
    if action.batch_id is None:
        raise ValueError("Discord question controls require a batch id")
    view = discord.ui.LayoutView(timeout=None)
    container = discord.ui.Container(
        discord.ui.TextDisplay(question_page_content(actions, answers, page=page)),
        accent_color=discord.Color.blurple(),
    )
    saved = answers.get(action.id, "")
    choices = list(action.args.get("choices") or [])
    buttons: list[DiscordQuestionChoiceButton | DiscordQuestionAnswerButton] = []
    if action.args.get("multi_select") and choices:
        options = [
            discord.SelectOption(
                label=choice[:100],
                value=str(index),
                default=isinstance(saved, list) and choice in saved,
            )
            for index, choice in enumerate(choices)
        ]
        # A select menu fills its row alone.
        container.add_item(
            discord.ui.ActionRow().add_item(
                DiscordQuestionPicksSelect(action.batch_id, action.id, options)
            )
        )
    else:
        buttons = [
            DiscordQuestionChoiceButton(
                action.batch_id,
                action.id,
                index,
                choice,
                selected=choice == saved,
            )
            for index, choice in enumerate(choices)
        ]
    buttons.append(
        DiscordQuestionAnswerButton(
            action.batch_id,
            action.id,
            label="Other…" if choices else "Write an answer…",
            selected=isinstance(saved, str)
            and action.id in answers
            and saved not in choices,
        )
    )
    # A row holds five buttons, so a fifth choice pushes Other… onto the next.
    for start in range(0, len(buttons), 5):
        row = discord.ui.ActionRow()
        for button in buttons[start : start + 5]:
            row.add_item(button)
        container.add_item(row)
    container.add_item(discord.ui.Separator())
    navigation_row = discord.ui.ActionRow()
    if page > 0:
        navigation_row.add_item(DiscordQuestionNavButton(action.batch_id, page, "back"))
    navigation_row.add_item(
        DiscordQuestionNavButton(
            action.batch_id,
            page,
            "next" if page < len(actions) - 1 else "submit",
        )
    )
    container.add_item(navigation_row)
    view.add_item(container)
    return view


def question_summary_view(content: str) -> discord.ui.LayoutView:
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(
        discord.ui.Container(
            discord.ui.TextDisplay(content),
            accent_color=discord.Color.blurple(),
        )
    )
    return view


def question_summary_content(
    actions: list[DeferredQuestion],
    answers: dict[UUID7, QuestionAnswer],
    *,
    responder_id: str = "",
) -> str:
    footer = f"\n\nAnswered by <@{responder_id}>" if responder_id else ""
    content = "**Answers submitted**"
    for index, action in enumerate(actions, start=1):
        answer = answer_text(answers.get(action.id))
        entry = (
            f"\n\n**{index}. {question_text(action)[:200]}**\n"
            f"**Answer:** {answer or '[No answer provided]'}"
        )
        remaining = 2000 - len(content) - len(footer)
        if remaining <= 0:
            break
        if len(entry) > remaining:
            content = f"{content}{entry[: remaining - 1]}…"
            break
        content = f"{content}{entry}"
    return f"{content}{footer}"
