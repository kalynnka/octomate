"""Execute explicit command intent on its selected conversation, without routing text."""

from contextlib import AsyncExitStack
from dataclasses import dataclass

from pydantic_graph import BaseNode, End, GraphRunContext

from octomate.reflex.nodes.scheme import Scheme
from octomate.reflex.nodes.summon import Summon
from octomate.reflex.nodes.teleport import Teleport
from octomate.reflex.state import (
    ReflexDeps,
    ReflexGraphResult,
    ReflexState,
)
from octomate.schemas.commands import CommandError, CommandResult
from octomate.schemas.triage import AgentRouteKey
from octomate.signals import CommandSignal
from octomate.telemetry import reflex_logfire


@dataclass
class Command(BaseNode[ReflexState, ReflexDeps, ReflexGraphResult]):
    """Own one command invocation through direct feedback or an ordinary agent stream."""

    signal: CommandSignal

    @reflex_logfire.instrument("reflex.command", extract_args=False)
    async def run(
        self,
        ctx: GraphRunContext[ReflexState, ReflexDeps],
    ) -> Summon | Scheme | Teleport | End[ReflexGraphResult]:
        context = self.signal.context
        deps, state = ctx.deps, ctx.state
        agent = deps.agent(context.agent_id)
        target = deps.resolve_target(context.address)
        state.source_target = state.target = target
        state.run_name = "command"
        state.decision = None
        state.selection = AgentRouteKey(context.agent_id, context.model)
        conversation = context.conversation
        state.conversation_id = conversation.id if conversation else None
        session, suspender, capabilities = await deps.resources(state)
        async with deps.finalizing(state):
            async with AsyncExitStack() as stack:
                validated = await stack.enter_async_context(
                    agent.commands.validate(
                        agent,
                        context,
                        self.signal.intent,
                        delivery_id=self.signal.delivery_id,
                        session=session,
                        preferences=state.resolved_preferences[agent.id],
                    )
                )
                if isinstance(validated, CommandResult | CommandError):
                    await deps.present_command(suspender, validated)
                    return End(validated)
                await deps.prepare_user(
                    state,
                    validated.profile,
                    session=session,
                    suspender=suspender,
                    capabilities=capabilities,
                )
                state.interruption.check()
                output = await stack.enter_async_context(
                    agent.commands.execute(
                        agent,
                        context,
                        self.signal.intent,
                        validated,
                        delivery_id=self.signal.delivery_id,
                        interruption=state.interruption,
                        deferred_suspender=suspender,
                        capabilities=capabilities,
                    )
                )
                if isinstance(output, CommandResult | CommandError):
                    await deps.present_command(suspender, output)
                    return End(output)
                state.decision = suspender.continuation_decision()
                result = await deps.drive(state, suspender, output)
                return await deps.finish(state, session, suspender, result)
