"""Thread listing, chat ledger, directives, interruption, and gateway operations."""

from typing import Annotated, Any, NotRequired, TypedDict

from arcanus import Page
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Security
from fastapi.exceptions import RequestValidationError
from pydantic import UUID7, BaseModel, Field, StringConstraints, ValidationError
from pydantic_ai.usage import RequestUsage

from octomate.auth import current_user
from octomate.base import Octomate
from octomate.dependencies import (
    agent_tentacles,
    application,
    conversation_manager,
    deferred_action_manager,
    invocation_manager,
    thread_manager,
)
from octomate.dependencies import nerves as nervous_system
from octomate.managers.conversation import ConversationManager, ConversationNotFound
from octomate.managers.deferred import DeferredActionManager
from octomate.managers.gateway import GatewayRefusal, OctomateSession
from octomate.managers.invocation import InvocationManager
from octomate.managers.thread import ThreadDetail, ThreadManager
from octomate.nerve import AgentTopic, Nerves
from octomate.schemas.comments import CommentData
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.deferred import DeferredActionBatch
from octomate.schemas.messages import ModelMessage, ModelRequest, ModelResponse
from octomate.schemas.operations import ThreadOperations
from octomate.schemas.pagination import DEFAULT_MESSAGE_PAGE_SIZE
from octomate.schemas.project import Project
from octomate.schemas.runs import AgentRunBrief
from octomate.schemas.segments import ReplyData
from octomate.schemas.thread import (
    MessageSearchHit,
    Thread,
    ThreadArtifact,
    ThreadCommand,
    ThreadKey,
    ThreadMessage,
    ThreadQuery,
)
from octomate.schemas.user import AgentPreferenceMap, User
from octomate.signals import DeferredActionBatchResponse, QuestionAnswer, StillAwake
from octomate.tentacles.agent import AgentTentacle
from octomate.tentacles.fastapi.base import (
    FastapiDirective,
    FastapiTentacle,
    RouteLockedError,
)
from octomate.tentacles.fastapi.routers.dependencies import (
    MessageQuery,
    accessible_conversation_id,
    accessible_thread,
    controlled_thread,
    thread_gateway,
)
from octomate.types.permissions import AgentPermissionMode
from octomate.types.threads import ThreadStatus


class ThreadMessageQuery(MessageQuery[ThreadMessage]):
    unbound: bool = Field(
        default=False, description="Only chat rows not bound to a model message."
    )


class TimelineSearch(BaseModel):
    query: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)
    ]
    conversation_id: UUID7 | None = None
    before: UUID7 | None = None
    cursor: int = Field(default=0, ge=0)
    limit: int = Field(default=50, ge=1, le=100)


class DirectiveBody(BaseModel):
    """The body of a directive sent to a thread.

    The text, and the route, project, and posture a thread's first directive may
    pick.
    """

    text: str
    reviews: list[CommentData] = Field(
        default_factory=list,
        description="File and line annotations in submission order.",
    )
    attachment_ids: list[UUID7] = Field(
        default_factory=list,
        description="Stored file IDs owned by the authenticated sender.",
    )
    message_id: str | None = None
    reply: ReplyData | None = Field(
        default=None, description="The earlier message quoted by this directive."
    )
    model: str | None = Field(
        default=None,
        description="A route id from GET /agents/routes ('agent:model'). Honored only "
        "on a thread's first directive; a differing pick on an owned thread is "
        "refused with 409 (re-routing needs a manual handoff).",
    )
    agents: AgentPreferenceMap = Field(
        default_factory=dict,
        repr=False,
        description="Preferences for this turn, keyed by agent tentacle ID.",
    )
    projects: list[UUID7] = Field(
        default_factory=list,
        description="Owned project IDs, primary first. Bound on the first directive; "
        "an empty selection creates a chat. The selection stays fixed for that thread.",
    )
    worktree: bool | None = Field(
        default=None,
        description="On creation, prepare a separate persistent Git worktree for each selected project. "
        "Requires Git 2.48+ in the selected habitat. Omit to use project directories directly; "
        "on continuation, omit to keep the thread's fixed choice.",
    )
    permission_mode: AgentPermissionMode | None = Field(
        default=None,
        description="A posture from GET /agents/permissions, in the vocabulary of the "
        "agent this thread is routed to, stored on that agent's conversation before "
        "the run. This is how a thread that does not exist yet gets one; an owned "
        "thread's is switched through PATCH /threads/conversations/{id}/permission-mode. "
        "Null asks for no change, and never clears a posture already stored.",
    )
    effort: str | None = Field(
        default=None,
        description="An effort level advertised by the selected model, stored before "
        "the first run. Null leaves the conversation's selection unchanged.",
    )


class TeleportBody(TypedDict):
    """Teleport opens a new thread at the destination by default.

    Only Trunkline destinations accept a `prompt` as the user's next message.
    """

    destination: ChannelAddress
    new_thread: NotRequired[bool]
    hint: Annotated[str, Field(min_length=1, max_length=1_000)]
    # Sent to the Trunkline thread the move lands in, as its user's next message.
    prompt: NotRequired[Annotated[str, Field(min_length=1, max_length=8_000)]]


class SummonBody(TypedDict):
    """The agent and model taking over a conversation, their starting brief
    and the hint recorded with the handoff."""

    agent_id: str
    model: str
    brief: Annotated[str, Field(min_length=1, max_length=8_000)]
    hint: Annotated[str, Field(min_length=1, max_length=1_000)]
    effort: NotRequired[str | None]


def build_threads_router(channel: FastapiTentacle) -> APIRouter:
    """Build thread, conversation, batch, directive, and gateway routes."""
    router = APIRouter(prefix="/threads")

    @router.get(
        "",
        summary="Threads this user participates in",
        response_model_exclude={"items": {"__all__": {"messages", "parent"}}},
    )
    async def list_thread(
        threads: Annotated[ThreadManager, Depends(thread_manager)],
        user: Annotated[User, Security(current_user, scopes=["api:read"])],
        criteria: Annotated[ThreadQuery, Query()],
    ) -> Page[Thread]:
        """List threads the user participates in. Continue with the cursor alone."""
        try:
            return await threads.list_thread(criteria, user_id=user.id)
        except ValidationError as error:
            raise RequestValidationError(error.errors()) from error

    @router.get("/{thread_id}", response_model_exclude={"messages", "parent"})
    async def read_thread(
        thread: Annotated[Thread, Security(accessible_thread, scopes=["api:read"])],
    ) -> Thread:
        """Read a thread and its handoffs by ID across all channels."""
        return thread

    @router.patch("/{thread_id}/status", status_code=204, response_model=None)
    async def update_thread_status(
        status: Annotated[ThreadStatus, Body(embed=True)],
        thread: Annotated[Thread, Security(controlled_thread, scopes=["api:write"])],
        threads: Annotated[ThreadManager, Depends(thread_manager)],
    ) -> None:
        """Archive or restore a thread owned by the current user."""
        await threads.set_status(thread, status)

    @router.get("/{thread_id}/projects")
    async def thread_projects(
        thread: Annotated[Thread, Security(controlled_thread, scopes=["api:read"])],
    ) -> list[Project]:
        """The saved selection, primary first; empty for an unbound chat."""
        return thread.selected_projects

    @router.get(
        "/{thread_id}/detail",
        response_model_exclude={"batches": {"__all__": {"requests"}}},
    )
    async def thread_detail(
        thread_id: UUID7,
        user: Annotated[User, Security(current_user, scopes=["api:read"])],
        threads: Annotated[ThreadManager, Depends(thread_manager)],
        conversation_id: UUID7 | None = None,
        limit: Annotated[int, Query(ge=1, le=500)] = DEFAULT_MESSAGE_PAGE_SIZE,
    ) -> ThreadDetail:
        """Open a thread or child with the latest page of each applicable ledger."""
        try:
            detail = await threads.detail(
                thread_id, user.id, conversation_id=conversation_id, limit=limit
            )
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error
        except ConversationNotFound as error:
            raise HTTPException(404, str(error)) from error
        if detail is None:
            raise HTTPException(404, "no thread")
        return detail

    @router.get(
        "/{thread_id}/messages",
        summary="The thread's chat ledger, newest first, a page at a time",
        response_model=Page[ThreadMessage | ThreadCommand | ThreadArtifact],
        response_model_exclude={"items": {"__all__": {"model_messages"}}},
    )
    async def thread_messages(
        thread: Annotated[Thread, Security(accessible_thread, scopes=["api:read"])],
        threads: Annotated[ThreadManager, Depends(thread_manager)],
        query: Annotated[ThreadMessageQuery, Query()],
    ) -> Page[ThreadMessage]:
        """Every row the thread shows, including command receipts and artifact references.
        `cursor` continues the query from a page's `next_cursor`. `unbound` keeps to the rows no
        model message of the thread carries — notices, commands, a chat room's
        talk — since the rest arrive bound to the model messages they prompted or
        delivered."""
        try:
            return await threads.messages_page(
                thread.id, unbound=query.unbound, limit=query.limit, query=query
            )
        except ValidationError as error:
            raise RequestValidationError(error.errors()) from error

    @router.post("/{thread_id}/messages/search")
    async def search_timeline(
        thread: Annotated[Thread, Security(controlled_thread, scopes=["api:read"])],
        threads: Annotated[ThreadManager, Depends(thread_manager)],
        conversations: Annotated[ConversationManager, Depends(conversation_manager)],
        body: TimelineSearch,
    ) -> Page[MessageSearchHit]:
        if body.conversation_id is not None:
            await accessible_conversation_id(
                body.conversation_id, thread, conversations
            )
        return await threads.search_timeline(
            thread.id,
            body.query,
            conversation_id=body.conversation_id,
            before=body.before,
            offset=body.cursor,
            limit=body.limit,
        )

    @router.post(
        "/{thread_key}/messages",
        status_code=202,
        response_model=None,
        summary="Send a directive; its run shows on the thread's live socket",
        description="`thread_key` is the trunkline platform thread id (not the "
        "row id): a fresh key creates the thread, an existing one continues it.",
    )
    async def send_directive(
        thread_key: str,
        body: DirectiveBody,
        user: Annotated[User, Security(current_user, scopes=["api:write"])],
    ) -> None:
        directive = FastapiDirective(
            thread_id=thread_key,
            user=user,
            text=body.text,
            reviews=body.reviews,
            attachment_ids=body.attachment_ids,
            message_id=body.message_id,
            reply=body.reply,
            model=body.model,
            agents=body.agents,
            projects=body.projects,
            worktree=body.worktree,
            permission_mode=body.permission_mode,
            effort=body.effort,
        )
        try:
            await channel.handle_directive(directive)
        except (RouteLockedError, StillAwake) as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @router.get(
        "/{thread_id}/conversations",
        summary="The thread's agent conversations, each with its runs",
        response_model_exclude={
            "__all__": {
                "messages": True,
                "runs": {"__all__": {"messages"}},
            }
        },
    )
    async def thread_conversations(
        thread: Annotated[Thread, Security(controlled_thread, scopes=["api:read"])],
        conversations: Annotated[ConversationManager, Depends(conversation_manager)],
    ) -> list[Conversation]:
        """Subagent conversations included — they name their parent, so a reader
        can fold them under the run whose tool call spawned them.

        The runs come without their model messages: a thread's run can hold
        thousands, which `/conversations/messages` serves a page at a time."""
        return await conversations.for_thread(thread.id)

    @router.get(
        "/{thread_id}/conversations/messages",
        summary="The model messages of the thread's own conversations, newest first",
        response_model=Page[ModelRequest | ModelResponse],
        response_model_exclude={
            "items": {"__all__": {"thread_messages": {"__all__": {"model_messages"}}}}
        },
    )
    async def thread_model_messages(
        thread: Annotated[Thread, Security(controlled_thread, scopes=["api:read"])],
        conversations: Annotated[ConversationManager, Depends(conversation_manager)],
        query: Annotated[MessageQuery[ModelMessage], Query()],
    ) -> Page[ModelRequest | ModelResponse]:
        """Every run of the thread's own agents, as one stream across its
        conversations, a page at a time: where the thinking and the tool calls are.
        Each message carries the chat rows bound to it — who asked, in their own
        words, and what was delivered. `cursor` is a page's `next_cursor`."""
        try:
            return await conversations.messages_page(
                thread.id, limit=query.limit, query=query
            )
        except ValidationError as error:
            raise RequestValidationError(error.errors()) from error

    @router.get("/{thread_id}/usage")
    async def thread_usage(
        thread: Annotated[Thread, Security(controlled_thread, scopes=["api:read"])],
        conversations: Annotated[ConversationManager, Depends(conversation_manager)],
    ) -> RequestUsage:
        """Every token the thread's own conversations spent, summed over their
        responses — the total a reader paging the ledger cannot add up itself."""
        return await conversations.usage(thread.id)

    @router.post("/{thread_id}/runs/briefs")
    async def thread_run_briefs(
        thread: Annotated[Thread, Security(controlled_thread, scopes=["api:read"])],
        run_ids: Annotated[list[str], Body(embed=True, min_length=1, max_length=200)],
        conversations: Annotated[ConversationManager, Depends(conversation_manager)],
    ) -> list[AgentRunBrief]:
        """Lightweight summaries for the requested agent runs in this thread
        (across parent and subagent conversations), fetched lazily on hover."""
        return await conversations.run_briefs(thread.id, run_ids)

    @router.get(
        "/{thread_id}/conversations/{conversation_id}/messages",
        summary="The model messages of one conversation, newest first",
        response_model=Page[ModelRequest | ModelResponse],
        response_model_exclude={
            "items": {"__all__": {"thread_messages": {"__all__": {"model_messages"}}}}
        },
    )
    async def conversation_model_messages(
        thread: Annotated[Thread, Security(controlled_thread, scopes=["api:read"])],
        conversation_id: Annotated[
            UUID7, Security(accessible_conversation_id, scopes=["api:read"])
        ],
        conversations: Annotated[ConversationManager, Depends(conversation_manager)],
        query: Annotated[MessageQuery[ModelMessage], Query()],
    ) -> Page[ModelRequest | ModelResponse]:
        """One conversation's runs, including the chat rows bound to each message.
        `cursor` continues the query from a page's `next_cursor`."""
        try:
            return await conversations.messages_page(
                thread.id,
                conversation_id=conversation_id,
                limit=query.limit,
                query=query,
            )
        except ValidationError as error:
            raise RequestValidationError(error.errors()) from error

    @router.get("/{thread_id}/conversations/{conversation_id}/usage")
    async def conversation_usage(
        thread: Annotated[Thread, Security(controlled_thread, scopes=["api:read"])],
        conversation_id: Annotated[
            UUID7, Security(accessible_conversation_id, scopes=["api:read"])
        ],
        conversations: Annotated[ConversationManager, Depends(conversation_manager)],
    ) -> RequestUsage:
        """Every token one conversation spent, summed over all its responses."""
        return await conversations.usage(thread.id, conversation_id=conversation_id)

    @router.patch(
        "/conversations/{conversation_id}/permission-mode",
        summary="Switch the approval posture this conversation's agent works under",
        response_model_exclude={"messages", "runs"},
    )
    async def set_permission_mode(
        conversation_id: UUID7,
        agents: Annotated[dict[str, AgentTentacle[Any, Any]], Depends(agent_tentacles)],
        invocations: Annotated[InvocationManager, Depends(invocation_manager)],
        threads: Annotated[ThreadManager, Depends(thread_manager)],
        conversations: Annotated[ConversationManager, Depends(conversation_manager)],
        user: Annotated[User, Security(current_user, scopes=["api:write"])],
        permission_mode: Annotated[
            AgentPermissionMode | None,
            Body(
                embed=True,
                description="A posture from GET /agents/permissions, in this conversation's "
                "own agent's vocabulary. Null clears it: nothing is declared and the agent's "
                "configured default decides again.",
            ),
        ] = None,
    ) -> Conversation:
        """Change the selection through the owning agent, including live updates
        where its runtime supports them. Pending approval cards stay separate.
        """
        try:
            conversation = await conversations.get(conversation_id, with_runs=False)
        except ValueError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        thread = await controlled_thread(conversation.thread_id, threads, user)
        if thread.kind == "native_thread":
            raise HTTPException(409, "Synced native sessions are read-only.")
        try:
            agent = agents.get(conversation.agent_tentacle_id)
            if agent is None:
                raise ValueError(
                    "This conversation has no driven agent to set permissions on"
                )
            default = None
            if permission_mode is None:
                preferences = await invocations.resolve(agent, user.id)
                default = preferences.get("permission_mode")
            return await agent.set_permission_mode(
                conversation, permission_mode, default=default
            )
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @router.patch(
        "/conversations/{conversation_id}/effort",
        summary="Set the reasoning effort this conversation's runs ask for",
        response_model_exclude={"messages", "runs"},
    )
    async def set_effort(
        conversation_id: UUID7,
        agents: Annotated[dict[str, AgentTentacle[Any, Any]], Depends(agent_tentacles)],
        invocations: Annotated[InvocationManager, Depends(invocation_manager)],
        threads: Annotated[ThreadManager, Depends(thread_manager)],
        conversations: Annotated[ConversationManager, Depends(conversation_manager)],
        user: Annotated[User, Security(current_user, scopes=["api:write"])],
        effort: Annotated[
            str | None,
            Body(
                embed=True,
                description="A level the thread's route supports, as GET /agents lists them. "
                "Null clears it: nothing is declared and the runtime's own default decides.",
            ),
        ] = None,
    ) -> Conversation:
        """Validate the level against the model the thread runs on, then store it.
        The next run reads it; a run already going keeps the level it started at.
        """
        try:
            conversation = await conversations.get(conversation_id, with_runs=False)
        except ValueError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        thread = await controlled_thread(conversation.thread_id, threads, user)
        agent = agents.get(conversation.agent_tentacle_id)
        if thread.kind == "native_thread":
            raise HTTPException(409, "Synced native sessions are read-only.")
        if agent is None:
            raise HTTPException(
                status_code=422,
                detail="This conversation has no driven agent to set effort on",
            )
        if effort is not None:
            try:
                preferences = await invocations.resolve(agent, user.id)
                await invocations.resolve_effort(
                    agent,
                    conversation,
                    model=conversation.model or preferences.get("model"),
                    effort=effort,
                    preferences=preferences,
                )
            except ValueError as error:
                raise HTTPException(status_code=422, detail=str(error)) from error
        return await conversations.set_effort(conversation, effort)

    @router.get(
        "/{thread_id}/batches",
        summary="Pending actions and approval decisions, oldest first",
        response_model_exclude={"__all__": {"requests"}},
    )
    async def thread_batches(
        thread: Annotated[Thread, Security(controlled_thread, scopes=["api:read"])],
        deferred_actions: Annotated[
            DeferredActionManager, Depends(deferred_action_manager)
        ],
    ) -> list[DeferredActionBatch]:
        """Restore waiting actions and past decisions without exposing the
        agent's internal tool-call requests."""
        return await deferred_actions.for_thread(thread.id, include_decisions=True)

    @router.post(
        "/batches/{batch_id}/resolve",
        status_code=202,
        response_model=None,
        summary="Answer a deferred-action batch; the resumed run shows on the "
        "thread's live socket",
    )
    async def resolve_batch(
        batch_id: UUID7,
        app: Annotated[Octomate, Depends(application)],
        nerves: Annotated[Nerves, Depends(nervous_system)],
        user: Annotated[User, Security(current_user, scopes=["api:write"])],
        threads: Annotated[ThreadManager, Depends(thread_manager)],
        conversations: Annotated[ConversationManager, Depends(conversation_manager)],
        deferred_actions: Annotated[
            DeferredActionManager, Depends(deferred_action_manager)
        ],
        answers: Annotated[
            dict[UUID7, QuestionAnswer],
            Body(default_factory=dict, description="Answers keyed by action id."),
        ],
        approvals: Annotated[
            dict[UUID7, bool],
            Body(default_factory=dict, description="Approvals keyed by action id."),
        ],
        allow_session: Annotated[
            bool,
            Body(
                description="Keep approved tools allowed for the rest of the session."
            ),
        ] = False,
    ) -> None:
        try:
            batch = await deferred_actions.get_batch(batch_id)
        except ValueError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        conversation = await conversations.get(batch.conversation_id, with_runs=False)
        thread = await controlled_thread(conversation.thread_id, threads, user)
        if thread.kind == "native_thread":
            raise HTTPException(409, "Synced native sessions are read-only.")
        if batch.status != "pending":
            # A resolved batch must not resume twice (double-click, retry).
            raise HTTPException(status_code=409, detail=f"batch already {batch.status}")
        if (
            batch.response_mode == "resume"
            and ThreadKey.model_validate(batch.source_address) in app.active_reflexes
        ):
            # The kick would wait out the turn running there, holding this
            # request open for as long.
            raise HTTPException(status_code=409, detail=str(StillAwake()))
        nerves.signals.dispatch(
            AgentTopic(batch.agent_tentacle_id),
            DeferredActionBatchResponse(
                batch_id=batch_id,
                responder_id=str(user.id),
                answers=answers,
                approvals=approvals,
                allow_session=allow_session,
            ),
        )

    @router.post("/{thread_id}/interrupt", status_code=202, response_model=None)
    async def interrupt_thread(
        app: Annotated[Octomate, Depends(application)],
        thread: Annotated[Thread, Security(accessible_thread, scopes=["api:write"])],
    ) -> None:
        """Request interruption; the live socket reports when cleanup finishes."""
        if thread.kind == "native_thread":
            raise HTTPException(409, "Synced native sessions are read-only.")
        if not app.interrupt_thread(thread.key):
            raise HTTPException(409, "This thread has no active run.")

    @router.get("/{thread_id}/operations")
    async def thread_operations(
        session: Annotated[
            OctomateSession, Security(thread_gateway, scopes=["api:read"])
        ],
    ) -> ThreadOperations:
        return await session.operations

    @router.get(
        "/{thread_id}/channels/{channel_id}/addresses",
        summary="List one level of a connected channel's destinations",
    )
    async def list_addresses(
        channel_id: str,
        session: Annotated[
            OctomateSession, Security(thread_gateway, scopes=["api:read"])
        ],
        inside: Annotated[str | None, Query(max_length=200)] = None,
    ) -> list[ChannelAddress]:
        try:
            return await session.list_addresses(channel_id, inside)
        except GatewayRefusal as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.post("/{thread_id}/teleport", status_code=202, response_model=None)
    async def teleport_thread(
        body: TeleportBody,
        session: Annotated[
            OctomateSession, Security(thread_gateway, scopes=["api:write"])
        ],
        nerves: Annotated[Nerves, Depends(nervous_system)],
    ) -> None:
        prompt = body.get("prompt")
        # Only Trunkline threads accept directives here.
        if prompt is not None and body["destination"].channel_tentacle_id != channel.id:
            raise HTTPException(
                409, "A prompt can follow a teleport only into a Trunkline thread."
            )
        try:
            await session.teleport(
                destination=body["destination"],
                new_thread=body.get("new_thread", True),
                hint=body["hint"],
                prompt=prompt,
            )
            signal = session.thread_operation()
            nerves.signals.dispatch(AgentTopic(signal.agent_id), signal)
        except (GatewayRefusal, StillAwake) as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.post("/{thread_id}/summon", status_code=202, response_model=None)
    async def summon_thread(
        body: SummonBody,
        session: Annotated[
            OctomateSession, Security(thread_gateway, scopes=["api:write"])
        ],
        nerves: Annotated[Nerves, Depends(nervous_system)],
    ) -> None:
        try:
            await session.summon(
                agent_id=body["agent_id"],
                model=body["model"],
                hint=body["hint"],
                reason="Summon requested from Trunkline",
                brief=body["brief"],
                effort=body.get("effort"),
            )
            signal = session.thread_operation()
            nerves.signals.dispatch(AgentTopic(signal.agent_id), signal)
        except (GatewayRefusal, StillAwake) as exc:
            raise HTTPException(409, str(exc)) from exc

    return router
