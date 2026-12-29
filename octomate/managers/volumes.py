"""The logical volume registry and shared storage resolution."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from anyio import CancelScope
from anyio import Path as AsyncPath
from pydantic import UUID7
from uuid_utils.compat import uuid7

from octomate.database import async_session
from octomate.managers.base import Locks, Manager
from octomate.managers.storages import HostStorageManager
from octomate.schemas.volumes import Volume
from octomate.types.volumes import ProtectedPath, VolumeUsage


class VolumeManager(Manager, Locks[UUID7]):
    """Resolve volume records and shared storage handles without creating contents."""

    def __init__(
        self,
        *,
        host_storage: HostStorageManager,
    ) -> None:
        self.host_storage: HostStorageManager = host_storage
        self.protected_paths: dict[str, tuple[ProtectedPath, ...]] = {}

    def owner_root(self, owner_id: UUID7) -> Path:
        """Where one registered owner's volumes live in host storage."""
        return self.host_storage.owner_root(owner_id)

    def temporary(self, thread_id: UUID7) -> Volume:
        """An unregistered chat's ephemeral working volume without persistence."""
        return Volume(storage=self.host_storage.temporary(thread_id), ephemeral=True)

    async def resolve[VolumeT: Volume](self, volume: VolumeT) -> VolumeT:
        """Reuse this location's runtime coordination across separately loaded rows."""
        volume.storage = self.host_storage.get(volume.storage.path)
        return volume

    async def get(
        self,
        owner_id: UUID7,
        volume_id: UUID7 | None = None,
        *,
        thread_id: UUID7 | None = None,
        usage: VolumeUsage | None = None,
    ) -> Volume | None:
        """Look up an existing volume matching the supplied filters without registering or touching it."""
        if volume_id is None and thread_id is None and usage is None:
            raise ValueError("Volume lookup requires an ID, thread, or usage")
        if volume_id is None and thread_id is None and usage == "tree":
            raise ValueError("Tree volume lookup requires thread_id")
        expressions = [Volume["owner_id"] == owner_id]
        if volume_id is not None:
            expressions.append(Volume["id"] == volume_id)
        if thread_id is not None:
            expressions.append(Volume["thread_id"] == thread_id)
        if usage is not None:
            expressions.append(Volume["usage"] == usage)
        async with async_session() as session:
            volume = await session.one_or_none(Volume, expressions=expressions)
        return await self.resolve(volume) if volume is not None else None

    @asynccontextmanager
    async def create_project(
        self, owner_id: UUID7, project_id: UUID7
    ) -> AsyncGenerator[Volume]:
        """Allocate an empty persistent directory for a new project volume.

        Callers commit the yielded volume in their transaction; failure removes
        only this attempt's directory.
        """
        path = (
            self.host_storage.volumes_dir / str(owner_id) / "projects" / str(project_id)
        )
        volume = Volume(owner_id=owner_id, storage=self.host_storage.get(path))
        await AsyncPath(path).mkdir(parents=True)
        try:
            yield volume
        except BaseException:
            with CancelScope(shield=True):
                await asyncio.to_thread(shutil.rmtree, path)
                self.host_storage.directories.pop(volume.storage.path, None)
            raise

    async def release(self, volume: Volume) -> None:
        """Remove managed backing files for an inactive volume while its lock is held.

        Directories outside the managed volumes root are left untouched on disk.
        """
        storage = volume.storage
        managed_root = await AsyncPath(self.host_storage.volumes_dir).resolve()
        resolved_path = await AsyncPath(storage.path).resolve()
        if resolved_path.is_relative_to(managed_root) and resolved_path != managed_root:
            await storage.release()
        self.host_storage.directories.pop(storage.path, None)

    async def tree(self, owner_id: UUID7, thread_id: UUID7) -> Volume:
        """A registered chat's temporary working directory, independent of Git."""
        async with self.lock(thread_id), async_session() as session:
            volume = await session.one_or_none(
                Volume,
                expressions=[
                    Volume["owner_id"] == owner_id,
                    Volume["thread_id"] == thread_id,
                    Volume["usage"] == "tree",
                ],
            )
            if volume is None:
                volume_id = uuid7()
                volume = Volume(
                    id=volume_id,
                    owner_id=owner_id,
                    thread_id=thread_id,
                    usage="tree",
                    ephemeral=True,
                    storage=self.host_storage.get(
                        self.host_storage.volumes_dir
                        / str(owner_id)
                        / "tree"
                        / str(volume_id)
                    ),
                )
            else:
                volume.touch()
            session.add(volume)
            await session.commit()
        return await self.resolve(volume)

    async def slot(self, owner_id: UUID7, usage: VolumeUsage) -> Volume:
        """Register one persistent volume per owner and usage without preparing its contents."""
        async with self.lock(owner_id), async_session() as session:
            volume = await session.one_or_none(
                Volume,
                expressions=[
                    Volume["usage"] == usage,
                    Volume["owner_id"] == owner_id,
                ],
            )
            if volume is None:
                volume = Volume(
                    storage=self.host_storage.get(
                        self.host_storage.slot(owner_id, usage)
                    ),
                    usage=usage,
                    owner_id=owner_id,
                )
            else:
                volume.touch()
            if volume.is_profile:
                paths = {
                    path
                    for registered in self.protected_paths.values()
                    for path in registered
                }
                volume.protected_paths = sorted(paths.union(volume.protected_paths))
            session.add(volume)
            await session.commit()
            return await self.resolve(volume)
