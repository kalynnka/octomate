"""Live SDK server-request deferral bridge for Codex turns."""

from __future__ import annotations

import asyncio
import logging
from contextvars import Context, copy_context
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, NotRequired, TypedDict

from openai_codex.generated.v2_all import AgentMessageThreadItem
from openai_codex.models import Notification
from pydantic import TypeAdapter
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.tools import DeferredToolRequests

from octomate.events import ActionBatchEvent
from octomate.schemas.conversation import Conversation
from octomate.schemas.deferred import MAX_QUESTION_CHOICES, QuestionRequest
from octomate.tentacles.deferred import DeferredSuspender, Interjections
from octomate.types.json import JsonObject
from tentacles.codex.adapter import CODEX_PROVIDER_NAME

if TYPE_CHECKING:
    from tentacles.codex.base import CodexTentacle

logger = logging.getLogger(__name__)


@dataclass
class CodexBridgeContext:
    """The driven turn a Codex server request is answered for.

    Held by native thread ID while a turn runs, so shared SDK requests reach
    the correct conversation and channel context.
    """

    conversation: Conversation
    session_allowed: set[str]
    # What a request pauses the turn on, and how its batch reaches the turn's stream.
    suspender: DeferredSuspender | None
    interjections: Interjections[Notification]
    # Captured per turn: SDK transport threads have no run context.
    task_context: Context = field(default_factory=copy_context)


# The pinned SDK generates notifications but omits this server-request shape.
class CodexInputOption(TypedDict):
    """One choice offered on a Codex user-input question."""

    label: str
    description: str


class CodexInputQuestion(TypedDict):
    """One question in a Codex user-input request, with its optional choices."""

    id: str
    header: str
    question: str
    options: NotRequired[list[CodexInputOption] | None]


class CodexInputRequest(TypedDict):
    """The params of Codex's `item/tool/requestUserInput` server request."""

    itemId: str
    questions: list[CodexInputQuestion]


codex_input_adapter = TypeAdapter(CodexInputRequest)


class CodexDeferrals:
    """Bridge Codex SDK approval, elicitation, and user-input requests to humans."""

    agent: CodexTentacle
    contexts: dict[str, CodexBridgeContext]

    def __init__(self, agent: CodexTentacle) -> None:
        self.agent = agent
        self.contexts = {}

    async def handle_request(
        self, method: str, params: JsonObject | None
    ) -> JsonObject:
        thread_id = (params or {}).get("threadId")
        context = self.contexts.get(thread_id) if isinstance(thread_id, str) else None
        if context is None:
            if method == "item/tool/requestUserInput":
                return {"answers": {}}
            return self.deny(f"Octomate has no live context for {method}.")
        if method == "item/tool/requestUserInput":
            answer = self.answer_user_input(context=context, params=params)
        elif self.is_mcp_tool_approval(method, params):
            answer = self.answer_mcp_tool_approval(context=context, params=params or {})
        elif self.is_approval(method):
            answer = self.answer_approval(context=context, method=method, params=params)
        elif self.is_question(method):
            answer = self.answer_question(context=context, method=method, params=params)
        else:
            logger.warning("Unhandled Codex server request: %s", method)
            return {}
        return await asyncio.create_task(answer, context=context.task_context.copy())

    async def present_async_questions(
        self, item: AgentMessageThreadItem, *, suspender: DeferredSuspender | None
    ) -> ActionBatchEvent:
        """Async question items have no RPC to answer; replies continue the thread."""
        if suspender is None:
            raise RuntimeError("a Codex async question needs a suspender to present it")
        questions = [
            QuestionRequest(
                question=question.title,
                choices=(question.options or [])[:MAX_QUESTION_CHOICES] or None,
            )
            for question in item.questions or []
        ]
        return await suspender.request(
            DeferredToolRequests(
                calls=[
                    ToolCallPart(
                        tool_name="codex_async_user_input",
                        tool_call_id=item.id,
                        args={"questions": questions},
                        provider_name=CODEX_PROVIDER_NAME,
                    )
                ],
                metadata={item.id: {"kind": "codex_async_user_input"}},
            )
        )

    async def answer_user_input(
        self,
        *,
        context: CodexBridgeContext,
        params: JsonObject | None,
    ) -> JsonObject:
        """Present Codex's choices, including MCP consent, without choosing for
        the human. The reply must name Codex's question ids, not our card ids."""
        request = codex_input_adapter.validate_python(params)
        questions: list[QuestionRequest] = []
        for question in request["questions"]:
            options = (question.get("options") or [])[:MAX_QUESTION_CHOICES]
            questions.append(
                QuestionRequest(
                    question=question["question"],
                    choices=[option["label"] for option in options] or None,
                    hint="\n".join(
                        [
                            question["header"],
                            *(
                                f"{option['label']}: {option['description']}"
                                for option in options
                            ),
                        ]
                    ),
                )
            )
        batch, response = await self.agent.await_human(
            DeferredToolRequests(
                calls=[
                    ToolCallPart(
                        tool_name="codex_user_input",
                        tool_call_id=request["itemId"],
                        args={"questions": questions},
                        provider_name=CODEX_PROVIDER_NAME,
                    )
                ]
            ),
            suspender=context.suspender,
            sink=context.interjections,
            approval_timeout=self.agent.config.approval_timeout,
        )
        answers: JsonObject = {}
        if response is not None:
            for action in batch.questions:
                answer = response.answers.get(action.id)
                if answer:
                    question_id = request["questions"][action.position]["id"]
                    answers[question_id] = {
                        "answers": [answer] if isinstance(answer, str) else [*answer]
                    }
        return {"answers": answers}

    async def answer_approval(
        self,
        *,
        context: CodexBridgeContext,
        method: str,
        params: JsonObject | None,
    ) -> JsonObject:
        args = params or {}
        tool_name = self.approval_tool_name(method)
        if self.is_allowed(context, tool_name):
            return {"decision": "accept"}
        tool_call_id = self.request_id(method, args)
        requests = DeferredToolRequests(
            approvals=[
                ToolCallPart(
                    tool_name=tool_name,
                    args=args,
                    tool_call_id=tool_call_id,
                    provider_name=CODEX_PROVIDER_NAME,
                )
            ]
        )
        batch, response = await self.agent.await_human(
            requests,
            suspender=context.suspender,
            sink=context.interjections,
            approval_timeout=self.agent.config.approval_timeout,
        )
        action = next(iter(batch.approvals))
        approved = response is not None and bool(
            response.approvals.get(action.id, False)
        )
        if approved and response is not None and response.allow_session:
            context.session_allowed.add(tool_name)
            await self.agent.deps.conversations.grant_session_tool(
                context.conversation,
                tool_name,
            )
        if approved:
            return {"decision": "accept"}
        if response is None:
            return self.deny(
                f"The approval for {tool_name} expired without a response."
            )
        return self.deny(f"The user declined permission to run {tool_name}.")

    async def answer_mcp_tool_approval(
        self, *, context: CodexBridgeContext, params: JsonObject
    ) -> JsonObject:
        """Codex asking to run an MCP tool, as an approve-or-decline card in Codex's
        own words, which are the only place it names the tool, showing the
        arguments the call would run with."""
        server = str(params.get("serverName") or "mcp")
        tool_call_id = self.request_id("mcpServer/elicitation/request", params)
        message = params.get("message")
        meta = params.get("_meta")
        arguments = meta.get("tool_params") if isinstance(meta, dict) else None
        requests = DeferredToolRequests(
            approvals=[
                ToolCallPart(
                    tool_name=f"codex_mcp_{server}",
                    args=arguments if isinstance(arguments, dict) else {},
                    tool_call_id=tool_call_id,
                    provider_name=CODEX_PROVIDER_NAME,
                )
            ],
            metadata={tool_call_id: {"description": message}}
            if isinstance(message, str)
            else {},
        )
        batch, response = await self.agent.await_human(
            requests,
            suspender=context.suspender,
            sink=context.interjections,
            approval_timeout=self.agent.config.approval_timeout,
        )
        action = next(iter(batch.approvals))
        if response is not None and response.approvals.get(action.id, False):
            return {"action": "accept", "content": {}}
        return {"action": "decline"}

    async def answer_question(
        self,
        *,
        context: CodexBridgeContext,
        method: str,
        params: JsonObject | None,
    ) -> JsonObject:
        args = params or {}
        tool_call_id = self.request_id(method, args)
        question = self.question_from_request(method, args)
        requests = DeferredToolRequests(
            calls=[
                ToolCallPart(
                    tool_name="codex_user_input",
                    args={"questions": [question]},
                    tool_call_id=tool_call_id,
                    provider_name=CODEX_PROVIDER_NAME,
                )
            ]
        )
        batch, response = await self.agent.await_human(
            requests,
            suspender=context.suspender,
            sink=context.interjections,
            approval_timeout=self.agent.config.approval_timeout,
        )
        if response is None:
            return {"action": "decline", "message": "The user did not answer."}
        answers = [
            response.answers.get(action.id)
            for action in sorted(batch.questions)
            if response.answers.get(action.id)
        ]
        answer = "\n".join(
            item if isinstance(item, str) else ", ".join(item)
            for item in answers
            if item
        )
        if not answer:
            return {"action": "decline", "message": "The user did not answer."}
        content_key = self.question_content_key(args)
        return {"action": "accept", "content": {content_key: answer}, "answer": answer}

    @staticmethod
    def request_id(method: str, params: JsonObject) -> str:
        for key in ("itemId", "requestId", "id", "callId"):
            value = params.get(key)
            if isinstance(value, str):
                return value
        return method

    @staticmethod
    def deny(message: str) -> JsonObject:
        return {"decision": "deny", "message": message}

    @staticmethod
    def is_approval(method: str) -> bool:
        return method.endswith("/requestApproval") or "requestApproval" in method

    @staticmethod
    def approval_tool_name(method: str) -> str:
        if method == "item/commandExecution/requestApproval":
            return "codex_command_execution"
        if method == "item/fileChange/requestApproval":
            return "codex_file_change"
        stem = method.removesuffix("/requestApproval")
        sanitized = "".join(
            character if character.isalnum() else "_" for character in stem
        ).strip("_")
        return f"codex_{sanitized or 'approval'}"

    @staticmethod
    def is_allowed(context: CodexBridgeContext, tool_name: str) -> bool:
        # Only "allow for session" grants are left to check here. A posture that
        # forgoes review says so to the SDK — `auto_review` reviews there, and the
        # sandbox bounds the rest — so no request reaches this bridge to short-circuit.
        return tool_name in context.session_allowed

    @staticmethod
    def is_mcp_tool_approval(method: str, params: JsonObject | None) -> bool:
        """Codex's approval prompt for an MCP tool call, which it sends as an
        elicitation marked with the kind of approval it is."""
        if method != "mcpServer/elicitation/request" or params is None:
            return False
        meta = params.get("_meta")
        return (
            isinstance(meta, dict)
            and meta.get("codex_approval_kind") == "mcp_tool_call"
        )

    @staticmethod
    def is_question(method: str) -> bool:
        lowered = method.lower()
        return "elicitation" in lowered or "question" in lowered

    @staticmethod
    def question_from_request(method: str, params: JsonObject) -> QuestionRequest:
        question = (
            params.get("message") or params.get("question") or params.get("prompt")
        )
        if not isinstance(question, str) or not question.strip():
            question = f"Codex is requesting input for {method}."
        return QuestionRequest(question=question)

    @staticmethod
    def question_content_key(params: JsonObject) -> str:
        schema = params.get("requestedSchema")
        if not isinstance(schema, dict):
            return "answer"
        properties = schema.get("properties")
        if not isinstance(properties, dict) or len(properties) != 1:
            return "answer"
        key = next(iter(properties))
        return key if isinstance(key, str) and key else "answer"
