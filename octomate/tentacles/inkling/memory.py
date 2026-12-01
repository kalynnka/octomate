"""User memory accessed through the habitat that owns each invocation."""

import asyncio

from pydantic_ai.workspaces import WorkspaceBackend
from pydantic_ai_harness.memory import (
    FileMemoryStore,
    MemoryMutation,
    MemoryOperation,
)


class HabitatMemoryStore(FileMemoryStore):
    """Serialize mutations across transports opening the same owner's volume.

    Upstream FileMemoryStore coordinates one instance. Invocations need separate
    backends because their habitats have independent lifetimes. The config
    volume supplies their shared lock; upstream owns versions and receipts.
    """

    mutation_lock: asyncio.Lock

    def __init__(
        self, directory: str, workspace: WorkspaceBackend, lock: asyncio.Lock
    ) -> None:
        super().__init__(directory, workspace=workspace)
        self.mutation_lock = lock

    async def write(
        self,
        path: str,
        content: str,
        *,
        expected_version: str | None,
        operation: MemoryOperation | None = None,
    ) -> MemoryMutation:
        async with self.mutation_lock:
            return await super().write(
                path, content, expected_version=expected_version, operation=operation
            )

    async def delete(
        self,
        path: str,
        *,
        expected_version: str | None,
        operation: MemoryOperation | None = None,
    ) -> MemoryMutation:
        async with self.mutation_lock:
            return await super().delete(
                path, expected_version=expected_version, operation=operation
            )

    async def get_operation(self, operation: MemoryOperation) -> MemoryMutation | None:
        # Checking a replay can settle an interrupted write's receipt.
        async with self.mutation_lock:
            return await super().get_operation(operation)
