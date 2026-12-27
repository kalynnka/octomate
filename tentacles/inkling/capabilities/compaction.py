"""Persist accepted upstream compactions without changing their strategy."""

from pydantic_ai import RunContext
from pydantic_ai.capabilities import CompactionRequest, CompactionResult
from pydantic_ai_harness.compaction import (
    SummarizingCompaction as BaseSummarizingCompaction,
)

from tentacles.inkling.capabilities.persistence import StepPersistence


class SummarizingCompaction[DepsT](BaseSummarizingCompaction[DepsT]):
    async def compact_history(
        self, ctx: RunContext[DepsT], request: CompactionRequest
    ) -> CompactionResult | None:
        result = await super().compact_history(ctx, request)
        # The /compact command owns persistence outside a run.
        if result is None or request.reason == "manual":
            return result
        persistence = ctx.capabilities["step_persistence"]
        if not isinstance(persistence, StepPersistence):
            raise TypeError("Compaction requires Inkling's StepPersistence capability")
        await persistence.archive.record_rewrite(ctx, request.messages, result.messages)
        return result
