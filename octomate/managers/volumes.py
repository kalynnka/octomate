"""The logical volume registry and shared storage resolution."""

from __future__ import annotations

from pydantic import UUID7
from uuid_utils.compat import uuid7

from octomate.database import async_session
from octomate.managers.base import Locks, Manager
from octomate.managers.storages import HostStorageManager
from octomate.schemas.project import Project
from octomate.schemas.volumes import Volume
from octomate.tentacles.base import Tentacle
from octomate.types.volumes import VolumeUsage


class VolumeManager(Manager, Locks[UUID7]):
    """Resolve volume records and shared storage handles without creating contents."""

    def __init__(
        self,
        *,
        host_storage: HostStorageManager,
        tentacles: dict[str, Tentacle] | None = None,
    ) -> None:
        self.host_storage: HostStorageManager = host_storage
        self.tentacles: dict[str, Tentacle] = tentacles if tentacles is not None else {}

    async def resolve[VolumeT: Volume](self, volume: VolumeT) -> VolumeT:
        """Reuse this location's runtime coordination across separately loaded rows."""
        volume.storage = self.host_storage.get(volume.storage.path)
        return volume

    async def find(
        self, owner_id: UUID7, thread_id: UUID7, project_id: UUID7 | None
    ) -> Volume | None:
        """Read the selected project volume or an existing temporary chat volume."""
        volume: Volume | None
        async with async_session() as session:
            if project_id is not None:
                project = await session.one_or_none(
                    Project,
                    expressions=[
                        Project["id"] == project_id,
                        Project["owner_id"] == owner_id,
                    ],
                )
                volume = project.volume.value if project is not None else None
            else:
                volume = await session.one_or_none(
                    Volume,
                    expressions=[
                        Volume["owner_id"] == owner_id,
                        Volume["thread_id"] == thread_id,
                        Volume["usage"] == "tree",
                    ],
                )
        return await self.resolve(volume) if volume is not None else None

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
        """This owner's one volume of this kind, its row written now when there is
        none, and stamped as used either way.

        Kept across threads: every tree of theirs shares the same dependency environments,
        and every sandbox of theirs finds the same agent home.
        Registering it does not prepare its storage.
        """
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
            if usage == "home":
                # AgentTentacle imports the habitat and workspace managers.
                from octomate.tentacles.agent import AgentTentacle

                paths = {
                    path
                    for agent in self.tentacles.values()
                    if isinstance(agent, AgentTentacle) and agent.config is not None
                    for path in agent.config.protected_paths
                }
                volume.protected_paths = sorted(paths.union(volume.protected_paths))
            session.add(volume)
            await session.commit()
            return await self.resolve(volume)
