"""The canonical fake agents.

`FakeAgent` stands in for an `AgentTentacle` at the tentacle level: it records
run/stream calls and plays scripted outputs (a channel answer, deferred
requests, or a scenarios event script). The `Scripted*` builders operate at the
model level instead — they build real pydantic-ai agents around a scripted
`FunctionModel`, for tests that drive the actual react graph.
"""

from __future__ import annotations

import json
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Mapping,
    Sequence,
)
from dataclasses import InitVar, asdict, dataclass, field
from typing import ClassVar, Never, NotRequired, Unpack, cast, overload

from claude_agent_sdk import ClaudeAgentOptions, ResultMessage
from claude_agent_sdk.types import Message as ClaudeMessage
from octomate_protocol.gateway import GatewayTool
from pydantic import UUID7
from pydantic_ai import (
    AgentCapability,
    AgentModelSettings,
    AgentNativeTool,
    AgentRunResult,
    AgentRunResultEvent,
    RunContext,
    UsageLimits,
)
from pydantic_ai.agent.abstract import (
    AgentInstructions,
    AgentMetadata,
    EventStreamHandler,
    RunOutputDataT,
)
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
    ToolCallPart,
    UserContent,
)
from pydantic_ai.models import Model
from pydantic_ai.models.function import (
    AgentInfo,
    DeltaToolCall,
    DeltaToolCalls,
    FunctionModel,
)
from pydantic_ai.output import OutputSpec
from pydantic_ai.tools import DeferredToolRequests, DeferredToolResults
from pydantic_ai.toolsets import AbstractToolset
from typing_extensions import TypedDict

from octomate import Octomate
from octomate.config.agents import (
    AgentConfig,
    AgentRouteModelName,
    InklingConfig,
)
from octomate.config.habitat import HabitatMode
from octomate.config.models import ModelConfig
from octomate.managers.conversation import ConversationManager
from octomate.managers.gateway import OctomateSession
from octomate.managers.invocation import Invocation
from octomate.managers.project import ProjectManager
from octomate.managers.workspaces import WorkspaceManager
from octomate.nerve import Nerves
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.triage import (
    DIRECT_TARGET,
    TELEPORT_DEFER_KIND,
    DirectTarget,
    SchemeDecision,
    SchemeTarget,
    SummonDecision,
)
from octomate.tentacles.agent import AgentInk, AgentSpecInput, AgentTentacle
from octomate.tentacles.channel import ChannelOutput
from octomate.tentacles.deferred import DeferredSuspender
from octomate.tentacles.stream import ReactEventStream, ReactStreamEvent
from octomate.types.json import JsonObject
from octomate.types.model import ModelMeta
from octomate.types.permissions import InklingPermissionMode
from tentacles.inkling.agent import Agent
from tentacles.inkling.base import InklingTentacle
from tentacles.inkling.capabilities.ask import AskCapability
from tentacles.inkling.prompts import SYSTEM_PROMPT
from tests.support.managers import FakeVolumeManager, a_conversation_manager

FakeRunOutput = ChannelOutput
FAKE_CONTEXT = cast(RunContext[None], None)
ScriptedOutput = str | DeferredToolRequests


def inkling_config(
    *models: str,
    permission_mode: InklingPermissionMode = "default",
    gateway: bool = True,
) -> InklingConfig:
    return InklingConfig(
        models=[ModelConfig(name=name) for name in models],
        permission_mode=permission_mode,
        gateway=gateway,
    )


def override_model[Output, Deps](
    agent: AgentTentacle[Output, Deps],
    name: str,
    *,
    runtime: Model | str | None = None,
    meta: ModelMeta | None = None,
) -> None:
    """Replace one test route while preserving other routes and the SDK default."""
    models = dict(agent.models)
    if runtime is not None:
        assert isinstance(agent, (FakeAgent, InklingTentacle))
        agent.injected_models[name] = runtime
        models.setdefault(name, ModelMeta())
    if meta is not None:
        models[name] = meta
    agent.providers.register_models(agent.id, models, default=agent.default_model)


def _teleport_requests(
    hint: str,
    here: ChannelAddress,
    destination: str = "thread",
    project: str | None = None,
    *,
    resume: bool,
) -> DeferredToolRequests:
    """A reception run's `teleport` deferral — the suspender skips it and the graph
    forks + resumes. On the resumed run (deferred results present) the fake answers
    normally, so a teleport turn does not loop.

    `destination` is the handle a model would name, and the metadata is what the gate
    puts there once it has resolved one: a crossing carries the far channel and the
    account on it, and `thread` or `here` the current conversation."""
    crossing = destination not in ("thread", "here")
    return DeferredToolRequests(
        calls=[
            ToolCallPart(
                tool_name=GatewayTool.TELEPORT,
                args={"hint": hint, "destination": destination, "project": project},
                tool_call_id="call_teleport",
            )
        ],
        metadata={
            "call_teleport": {
                "kind": TELEPORT_DEFER_KIND,
                "hint": hint,
                "destination": asdict(
                    ChannelAddress(
                        channel_tentacle_id=destination,
                        chat_type="dm",
                        chat_id="",
                        user_id="ou_alice",
                    )
                    if crossing
                    else here
                ),
                "new_thread": destination != "here",
                "project": project or "",
                "ref": "",
                "resume": resume,
            }
        },
    )


def scheme_target(decision: SchemeDecision, session: OctomateSession) -> SchemeTarget:
    """What a model would have named to produce `decision`'s destination.

    Their direct messages on the channel the run is already on, or the channel it
    names for anywhere else — the same conversion the gate runs forwards.
    """
    here = session.conversation_address
    far = decision.destination.channel_tentacle_id
    if here is not None and far == here.channel_tentacle_id:
        return DIRECT_TARGET
    return DirectTarget(channel=far)


@dataclass
class RecordedRun:
    prompt: str | Sequence[UserContent] | None
    history: list[ModelMessage]
    address: ChannelAddress
    run_name: str | None
    invocation: Invocation
    thread_id: UUID7 | None = None
    source_thread_message_ids: list[UUID7] = field(default_factory=list)
    deferred_results: DeferredToolResults | None = None
    model: Model | str | None = None
    effort: str | None = None
    conversation_id: UUID7 | None = None
    interactive: bool = True
    instructions: AgentInstructions[None] = None
    capabilities: list[AgentCapability[None]] = field(default_factory=list)
    session: OctomateSession | None = None


class FakeRunOptions(TypedDict):
    conversation_address: ChannelAddress
    invocation: Invocation
    source_thread_message_ids: NotRequired[Sequence[UUID7] | None]
    run_name: NotRequired[str | None]
    interactive: NotRequired[bool]
    deferred_tool_results: NotRequired[DeferredToolResults | None]
    deferred_suspender: NotRequired[DeferredSuspender | None]
    instructions: NotRequired[AgentInstructions[None]]
    capabilities: NotRequired[Sequence[AgentCapability[None]] | None]
    deps: NotRequired[None]
    model_settings: NotRequired[AgentModelSettings[None] | None]
    usage_limits: NotRequired[UsageLimits | None]
    metadata: NotRequired[AgentMetadata[None] | None]
    output_retries: NotRequired[int | None]
    infer_name: NotRequired[bool]
    toolsets: NotRequired[Sequence[AbstractToolset[None]] | None]
    builtin_tools: NotRequired[Sequence[AgentNativeTool[None]] | None]
    event_stream_handler: NotRequired[EventStreamHandler[None] | None]
    spec: NotRequired[AgentSpecInput | None]


@dataclass
class FakeAgent(AgentTentacle[FakeRunOutput, None]):
    """Stands in for an AgentTentacle. Because the react graph is short-circuited
    here, the fake itself honors the AgentTentacle contract: when its output is a
    DeferredToolRequests it invokes the supplied suspender, exactly as react would.
    A streamed run and a plain one play the same script, and both are recorded in
    `turns`.
    """

    habitable: ClassVar[tuple[HabitatMode, ...]] = ("native", "workspace", "hosted")

    ink: AgentInk = field(default_factory=AgentInk)
    id: str = "inkling"
    config: AgentConfig = field(default_factory=lambda: AgentConfig(type="fake"))
    description: str = "fake agent"
    octomate: Octomate = field(default_factory=Octomate)
    nerves: Nerves = field(default_factory=Nerves)
    conversations: ConversationManager = field(default_factory=a_conversation_manager)
    projects: ProjectManager = field(
        default_factory=lambda: ProjectManager(volumes=FakeVolumeManager())
    )
    workspaces: WorkspaceManager = field(init=False)
    reception_output: ChannelOutput = "handled"
    reception_summon: SummonDecision | None = None
    reception_scheme: SchemeDecision | None = None
    # When set, the first reception run emits a `teleport` deferral with this hint;
    # the resumed run (deferred results present) falls through to `reception_output`.
    reception_teleport: str | None = None
    reception_teleport_destination: str = "thread"
    # The project the teleport carries, binding the thread landed in.
    reception_teleport_project: str | None = None
    # Whether the teleport asks to carry on at once where it lands.
    reception_teleport_resume: bool = True
    # When set, the first reception run records a teleport decision on the mounted
    # gateway's session — the way an external runtime's MCP tool does — and ends
    # its turn as the same deferral, the way that runtime's tentacle does once
    # interrupted on it; the resumed run gets `reception_output`.
    reception_recorded_teleport: str | None = None
    # What a streamed run yields in place of its bare result.
    reception_script: list[ReactStreamEvent[ChannelOutput]] | None = None
    injected_models: dict[AgentRouteModelName, Model | str] = field(
        default_factory=lambda: {
            "test": "fake-model",
            "deepseek:deepseek-v4-flash": "fake-model",
            "deepseek:deepseek-v4-pro": "fake-model",
            "opus": "fake-model",
            "opusplan[1m]": "fake-model",
        }
    )
    metadata: InitVar[Mapping[AgentRouteModelName, ModelMeta] | None] = None
    turns: list[RecordedRun] = field(default_factory=list)

    def __post_init__(
        self,
        metadata: Mapping[AgentRouteModelName, ModelMeta] | None,
    ) -> None:
        managers = self.octomate.managers.copy()
        managers["projects"] = self.projects
        managers["conversations"] = self.conversations
        super().__init__(self.id, self.octomate, config=self.config, **managers)

        default_meta = ModelMeta(
            self.description, efforts=("minimal", "low", "medium", "high", "xhigh")
        )
        self.providers.register_models(
            self.id,
            {
                name: default_meta
                if metadata is None
                else metadata.get(name, ModelMeta())
                for name in self.injected_models
            },
            default=next(iter(self.injected_models), None),
        )

    def runtime_model(self, name: str) -> Model | str:
        return self.injected_models[name]

    def adopt(self, workspaces: WorkspaceManager) -> None:
        """Use the graph's workspace manager when preparing test invocations."""
        self.workspaces = workspaces
        self.habitats = self.octomate.habitats
        self.invocations = self.octomate.invocations
        self.habitats["native"].workspaces = workspaces

    def resolve_model(
        self, model: AgentRouteModelName | None = None
    ) -> AgentRouteModelName | None:
        """Use the configured default, as Inkling does."""
        if not self.models:
            raise ValueError(f"agent {self.id!r} has no available model catalog")
        return self.default_model if model is None else super().resolve_model(model)

    @overload
    async def run(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        output_type: OutputSpec[RunOutputDataT],
        **options: Unpack[FakeRunOptions],
    ) -> Never: ...

    @overload
    async def run(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        output_type: None = None,
        **options: Unpack[FakeRunOptions],
    ) -> AgentRunResult[FakeRunOutput]: ...

    async def run(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        output_type: OutputSpec[RunOutputDataT] | None = None,
        **options: Unpack[FakeRunOptions],
    ) -> AgentRunResult[FakeRunOutput]:
        if output_type is not None:
            raise NotImplementedError("FakeAgent only supports scripted channel output")
        invocation = options["invocation"]
        conversation_address = options["conversation_address"]
        deferred_tool_results = options.get("deferred_tool_results")
        deferred_suspender = options.get("deferred_suspender")
        conversation = invocation.conversation
        session = self.octomate.gateway.get(conversation.id)
        self.turns.append(
            RecordedRun(
                invocation=invocation,
                prompt=user_prompt,
                history=list(conversation.messages),
                address=conversation_address,
                thread_id=conversation.thread_id,
                conversation_id=conversation.id,
                source_thread_message_ids=list(
                    options.get("source_thread_message_ids") or []
                ),
                run_name=options.get("run_name"),
                deferred_results=deferred_tool_results,
                model=invocation.model,
                effort=invocation.effort,
                interactive=options.get("interactive", True),
                instructions=options.get("instructions"),
                capabilities=list(options.get("capabilities") or []),
                session=session,
            )
        )
        results = [
            event.result
            async for event in self.reception(
                conversation_address,
                deferred_tool_results=deferred_tool_results,
                deferred_suspender=deferred_suspender,
                session=session,
            )
            if isinstance(event, AgentRunResultEvent)
        ]
        # ty loses the stream's output type when narrowing with isinstance.
        return results[-1]  # ty: ignore[unsound-return]

    @overload
    def run_stream_events(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        output_type: OutputSpec[RunOutputDataT],
        **options: Unpack[FakeRunOptions],
    ) -> Never: ...

    @overload
    def run_stream_events(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        output_type: None = None,
        **options: Unpack[FakeRunOptions],
    ) -> ReactEventStream[FakeRunOutput]: ...

    def run_stream_events(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        output_type: OutputSpec[RunOutputDataT] | None = None,
        **options: Unpack[FakeRunOptions],
    ) -> ReactEventStream[FakeRunOutput]:
        if output_type is not None:
            raise NotImplementedError("FakeAgent only supports scripted channel output")
        invocation = options["invocation"]
        conversation_address = options["conversation_address"]
        deferred_tool_results = options.get("deferred_tool_results")
        deferred_suspender = options.get("deferred_suspender")
        conversation = invocation.conversation
        session = self.octomate.gateway.get(conversation.id)
        self.turns.append(
            RecordedRun(
                invocation=invocation,
                prompt=user_prompt,
                history=list(conversation.messages),
                address=conversation_address,
                thread_id=conversation.thread_id,
                conversation_id=conversation.id,
                source_thread_message_ids=list(
                    options.get("source_thread_message_ids") or []
                ),
                run_name=options.get("run_name"),
                deferred_results=deferred_tool_results,
                model=invocation.model,
                effort=invocation.effort,
                capabilities=list(options.get("capabilities") or []),
                session=session,
            )
        )
        return ReactEventStream(
            self.reception(
                conversation_address,
                deferred_tool_results=deferred_tool_results,
                deferred_suspender=deferred_suspender,
                session=session,
            )
        )

    async def reception(
        self,
        conversation_address: ChannelAddress,
        *,
        deferred_tool_results: DeferredToolResults | None,
        deferred_suspender: DeferredSuspender | None,
        session: OctomateSession | None,
    ) -> AsyncGenerator[ReactStreamEvent[ChannelOutput]]:
        """The scripted turn as it streams, ending on its result."""
        hint = self.reception_recorded_teleport
        if hint is not None and deferred_tool_results is None:
            # Consumed on first use, or the resumed run would teleport forever.
            self.reception_recorded_teleport = None
            assert session is not None, (
                "a recorded teleport requires a registered gateway"
            )
            decision = await session.teleport(
                hint=hint, resume=self.reception_teleport_resume
            )
            deferral = decision.deferral("call_teleport")
            if deferred_suspender is not None:
                await deferred_suspender.suspend(deferral)
            yield AgentRunResultEvent(AgentRunResult(deferral))
            return
        scheme_decision = self.reception_scheme
        if scheme_decision is not None:
            # Cast once, like a model would: the receiving run in the DM must not
            # re-cast it, where the gate would (rightly) refuse.
            self.reception_scheme = None
            assert session is not None
            await session.scheme(
                hint=scheme_decision.hint,
                brief=scheme_decision.brief,
                destination=scheme_target(scheme_decision, session),
            )
            # And a closing line, like a model does: `scheme` is an ordinary tool
            # call, so the run carries on and writes a reply after it. Set
            # `reception_output=""` for one that moves without a word.
            yield AgentRunResultEvent(AgentRunResult(self.reception_output))
            return
        summon_decision = self.reception_summon
        if summon_decision is not None:
            assert session is not None
            assert summon_decision.model is not None
            await session.summon(
                agent_id=summon_decision.agent_id,
                model=summon_decision.model,
                reason=summon_decision.reason,
                hint=summon_decision.hint,
                brief=summon_decision.brief,
            )
            yield AgentRunResultEvent(AgentRunResult(""))
            return
        output = self.reception_output
        if self.reception_teleport is not None and deferred_tool_results is None:
            output = _teleport_requests(
                self.reception_teleport,
                conversation_address,
                self.reception_teleport_destination,
                self.reception_teleport_project,
                resume=self.reception_teleport_resume,
            )
        if isinstance(output, DeferredToolRequests) and deferred_suspender is not None:
            event = await deferred_suspender.suspend(output)
            if event is not None:
                yield event
        for event in self.reception_script or [
            AgentRunResultEvent(AgentRunResult(output))
        ]:
            yield event


@dataclass
class ScriptedTurn:
    """One turn of the conversation: one tool call to emit as a streamed delta."""

    tool_name: str
    args: JsonObject
    tool_call_id: str


@dataclass
class ScriptedStream:
    """FunctionModel stream callback: emits tool-call deltas or text output."""

    turns: list[ScriptedTurn | str]
    cursor: int = 0
    seen_output_tools: list[list[str]] = field(default_factory=list)
    __name__: str = "scripted_stream"

    def __call__(
        self, messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | DeltaToolCalls]:
        self.seen_output_tools.append([t.name for t in info.output_tools])
        turn = self.turns[self.cursor]
        self.cursor += 1
        return emit_scripted_turn(turn)


async def emit_scripted_turn(
    turn: ScriptedTurn | str,
) -> AsyncIterator[str | DeltaToolCalls]:
    if isinstance(turn, str):
        yield turn
        return
    yield {
        0: DeltaToolCall(
            name=turn.tool_name,
            json_args=json.dumps(turn.args),
            tool_call_id=turn.tool_call_id,
        )
    }


def build_scripted_agent(
    turns: list[ScriptedTurn | str],
) -> tuple[Agent[None, ScriptedOutput], ScriptedStream]:
    script = ScriptedStream(turns=turns)
    agent: Agent[None, ScriptedOutput] = Agent(
        FunctionModel(stream_function=script, model_name="scripted"),
        deps_type=type(None),
        output_type=[str, DeferredToolRequests],
        capabilities=[AskCapability()],
        system_prompt=SYSTEM_PROMPT,
    )
    return agent, script


def build_non_stream_agent() -> Agent[None, ScriptedOutput]:
    def respond(
        messages: list[ModelMessage],
        info: AgentInfo,
    ) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="all done!")])

    return Agent(
        FunctionModel(function=respond, model_name="scripted"),
        deps_type=type(None),
        output_type=[str, DeferredToolRequests],
        capabilities=[AskCapability()],
        system_prompt=SYSTEM_PROMPT,
    )


class RecordingClaudeClient:
    """`ClaudeSDKClient` stand-in that records the options a Claude run was launched
    with and drives no tools, so a test can read what the run asked the CLI for."""

    last_options: ClassVar[ClaudeAgentOptions | None] = None

    def __init__(
        self, options: ClaudeAgentOptions | None = None, transport: object = None
    ) -> None:
        RecordingClaudeClient.last_options = options

    async def __aenter__(self) -> RecordingClaudeClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def query(self, prompt: str) -> None:
        return None

    async def interrupt(self) -> None:
        raise AssertionError("Unexpected interruption of the recording client")

    async def receive_response(self) -> AsyncIterator[ClaudeMessage]:
        yield ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=1,
            session_id="s1",
            result="done",
        )
