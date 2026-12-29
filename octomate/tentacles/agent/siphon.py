"""An agent's siphon: receives signals on `Nerves.signals`, applies controls and
live deferral responses, and runs reflexes under this agent's thread ownership.

Symmetric counterpart to `octomate.tentacles.siphon.Siphon`: a channel's siphon
draws outbound events from `Nerves.events`, while an agent's siphon draws
inbound signals from `Nerves.signals` into the reflex graph.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack
from types import TracebackType
from typing import TYPE_CHECKING, Any, Self

from opentelemetry import trace
from pydantic_ai._utils import now_utc

from octomate.events import RunErrorEvent
from octomate.fibers import MemoryFiber
from octomate.managers.invocation import Interruption
from octomate.nerve import AgentTopic, ChannelTopic, Impulse, ThreadTopic
from octomate.schemas.commands import CommandError, CommandOutcomeEvent
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.thread import ThreadKey
from octomate.schemas.user import UserProfile
from octomate.signals import (
    AsleepSignal,
    AwakeSignal,
    CommandSignal,
    ContinueSignal,
    DeferredActionBatchResponse,
    DrivenAwakeSignal,
    DrivenGatewaySignal,
    NativeAwakeSignal,
    NativeGatewaySignal,
    Signal,
    StillAwake,
    SummonSignal,
)
from octomate.tentacles.agent.traits import DrivingTrait
from octomate.tentacles.stream import ReactStreamEvent

if TYPE_CHECKING:
    from octomate.reflex.state import ReflexGraphResult
    from octomate.tentacles.agent.base import AgentTentacle
    from octomate.tentacles.channel import ChannelOutput


class AgentSiphon:
    """Receives inbound signals for one agent and supervises its active reflexes."""

    agent: AgentTentacle[Any, Any]
    resources: AsyncExitStack
    signals: MemoryFiber[Signal] | None
    sensing_task: asyncio.Task[None] | None
    closing: bool
    reflexes: dict[
        ThreadKey, dict[asyncio.Task[ReflexGraphResult | None], Interruption]
    ]  # Owned execution tasks and their stop controls.

    def __init__(self, agent: AgentTentacle[Any, Any]) -> None:
        self.agent = agent
        self.resources = AsyncExitStack()
        self.signals = None
        self.sensing_task = None
        self.closing = False
        self.reflexes = {}

    async def __aenter__(self) -> Self:
        self.closing = False
        self.resources = AsyncExitStack()
        signals = MemoryFiber[Signal]()
        self.resources.enter_context(
            self.agent.deps.nerves.signals.accept(AgentTopic(self.agent.id), signals)
        )

        async def cancel_reflexes() -> None:
            self.closing = True
            tasks = [task for running in self.reflexes.values() for task in running]
            for task in tasks:
                task.cancel(
                    "Stopping active reflexes because agent "
                    f"{self.agent.id} is shutting down"
                )
            await asyncio.gather(*tasks, return_exceptions=True)

        self.resources.push_async_callback(cancel_reflexes)
        self.signals = signals
        self.sensing_task = asyncio.create_task(self.sensing(signals))

        def sensed(task: asyncio.Task[None]) -> None:
            signals.close()
            if not task.cancelled() and (error := task.exception()) is not None:
                logging.getLogger(type(self.agent).__module__).error(
                    "Agent %s signal receiver failed", self.agent.id, exc_info=error
                )

        self.sensing_task.add_done_callback(sensed)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        try:
            if self.signals is not None:
                self.signals.close_send()
            if self.sensing_task is not None:
                await self.sensing_task
        finally:
            self.signals = None
            self.sensing_task = None
            await self.resources.__aexit__(exc_type, exc_value, traceback)

    async def sensing(self, signals: MemoryFiber[Signal]) -> None:
        """Receive signals, apply controls and live answers, and start reflexes."""
        async for signal in signals:
            await self.sense(signal)

    async def sense(
        self,
        signal: Signal,
        *,
        source: AsyncGenerator[ReactStreamEvent[str]] | None = None,
    ) -> None:
        """Dispatch one signal. An uploader waits for its turn before reading on."""
        agent = self.agent
        match signal:
            case AsleepSignal(thread=ThreadKey() as thread):
                for control in list(self.reflexes.get(thread, {}).values()):
                    await control.request()
                return
            case AsleepSignal(invocation_id=invocation_id):
                if invocation_id is not None:
                    await agent.deps.invocations.interrupt(agent.id, invocation_id)
                return
            case DeferredActionBatchResponse():
                batch = await agent.deps.deferred_actions.get_batch(signal.batch_id)
                origin = batch.source_address
                if batch.response_mode != "resume":
                    pending = (
                        agent.pendings.get(batch.id)
                        if isinstance(agent, DrivingTrait)
                        else None
                    )
                    if pending is None:
                        thread = ThreadKey.model_validate(origin)
                        span = trace.get_current_span().get_span_context()
                        impulse = Impulse(
                            RunErrorEvent(
                                message="This live request is no longer awaiting a response",
                                trace_id=format(span.trace_id, "032x"),
                            ),
                            origin,
                            origin=thread,
                        )
                        agent.deps.nerves.events.deliver(
                            ChannelTopic(origin.channel_tentacle_id), impulse
                        )
                        agent.deps.nerves.events.deliver(ThreadTopic(thread), impulse)
                    elif not pending.done():
                        pending.set_result(signal)
                    return
            case DrivenAwakeSignal():
                origin = signal.destination or signal.address
            case NativeAwakeSignal():
                origin = signal.address
            case CommandSignal():
                origin = signal.context.address
            case SummonSignal():
                origin = signal.destination
            case ContinueSignal():
                origin = signal.origin
            case NativeGatewaySignal() | DrivenGatewaySignal():
                origin = signal.source
            case _:
                raise ValueError("Unsupported awake signal")
        if origin is None:
            raise ValueError("A reflex requires its original surface")
        thread = origin.key
        control = Interruption()
        task = asyncio.create_task(
            self.reflex(signal, origin=origin, interruption=control, source=source)
        )
        self.reflexes.setdefault(thread, {})[task] = control
        task.add_done_callback(self.relax)
        if source is not None:
            try:
                await task
            except asyncio.CancelledError:
                uploader = asyncio.current_task()
                if not self.closing or (uploader and uploader.cancelling()):
                    raise

    async def reflex(
        self,
        signal: AwakeSignal,
        *,
        origin: ChannelAddress,
        interruption: Interruption,
        source: AsyncGenerator[ReactStreamEvent[ChannelOutput]] | None = None,
    ) -> ReflexGraphResult | None:
        """Execute the driven or native entry under this agent's thread ownership."""
        # Graph nodes depend on AgentTentacle; load them after the agent package exists.
        from octomate.reflex.graph import Awake, run_reflex
        from octomate.reflex.state import ActiveReflex, ReflexDeps, ReflexState

        agent = self.agent
        host = agent.octomate
        thread = origin.key
        continuation = isinstance(signal, ContinueSignal) and signal.woke_at is not None
        if not continuation and thread in host.active_reflexes:
            if isinstance(signal, NativeAwakeSignal) or (
                isinstance(signal, DrivenAwakeSignal) and signal.destination is not None
            ):
                raise StillAwake()
            if isinstance(signal, CommandSignal):
                refusal = CommandError(status="busy", message=str(StillAwake()))
                async with agent.deps.nerves.events.publish(origin) as events:
                    await events.send(
                        Impulse(
                            CommandOutcomeEvent(
                                outcome=refusal, request_id=signal.request_id
                            ),
                            origin,
                        )
                    )
                return refusal
        source_address = signal.source_address if continuation else origin
        if isinstance(signal, DrivenAwakeSignal):
            source_address = signal.address
            profile = signal.messages[-1].sender
        elif isinstance(signal, CommandSignal):
            context = signal.context
            profile = UserProfile(
                channel_tentacle_id=context.address.channel_tentacle_id,
                channel_user_id=context.address.user_id,
                user_id=context.user_id,
            )
        elif isinstance(
            signal,
            SummonSignal
            | ContinueSignal
            | NativeAwakeSignal
            | NativeGatewaySignal
            | DrivenGatewaySignal,
        ):
            profile = signal.user_profile
        elif isinstance(signal, DeferredActionBatchResponse):
            batch = await agent.deps.deferred_actions.get_batch(signal.batch_id)
            profile = await agent.deps.users.profile(
                batch.source_address.channel_tentacle_id, batch.source_address.user_id
            )
            if profile is None:
                raise ValueError(
                    "The deferred run's original caller profile is missing"
                )
        else:
            raise ValueError("Unsupported awake signal")
        if isinstance(signal, DeferredActionBatchResponse | NativeGatewaySignal):
            while active := host.active_reflexes.get(thread):
                await asyncio.shield(active.asleep)
        async with agent.deps.nerves.events.publish(
            source_address, retain=True
        ) as impulses:
            state = ReflexState(user_profile=profile, interruption=interruption)
            deps = ReflexDeps(
                tentacles=host.tentacles,
                action_manager=agent.deps.deferred_actions,
                conversation_manager=agent.deps.conversations,
                files=agent.deps.files,
                gateway=agent.deps.gateway,
                invocations=agent.deps.invocations,
                projects=agent.deps.projects,
                thread_manager=agent.deps.threads,
                users=agent.deps.users,
                workspaces=agent.deps.workspaces,
                impulses=impulses,
                executor=agent.id,
                origin=origin,
                source=source,
            )
            if not continuation and (active := host.active_reflexes.get(thread)):
                state.thread = await Awake(signal).admit(deps, state, active=active)
                if state.thread is None or thread in host.active_reflexes:
                    return None
            if not continuation:
                host.active_reflexes[thread] = ActiveReflex(
                    now_utc(), agent.id, owner_id=profile.user_id
                )
            return await run_reflex(signal, origin=origin, state=state, deps=deps)

    def relax(self, task: asyncio.Task[ReflexGraphResult | None]) -> None:
        for thread, running in list(self.reflexes.items()):
            running.pop(task, None)
            if not running:
                del self.reflexes[thread]
        if not task.cancelled() and (error := task.exception()) is not None:
            logging.getLogger(type(self.agent).__module__).error(
                "Agent %s reflex failed", self.agent.id, exc_info=error
            )
