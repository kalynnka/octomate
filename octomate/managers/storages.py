"""Host-directory allocation and shared runtime handles."""

import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import get_args

from octomate_protocol.config import data_root
from pydantic import UUID7

from octomate.managers.base import Manager
from octomate.schemas.volumes.storage import HostDirectory
from octomate.types.volumes import PROFILE_DIRECTORY, HabitatUsage, VolumeUsage


@dataclass
class HostStorageManager(Manager):
    """Host storage layout and shared handles, resolved without creating contents."""

    root: Path = field(default_factory=data_root)  # Rows record paths relative to it.
    directories: dict[Path, HostDirectory] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        self.root = self.root.resolve()

    @property
    def volumes_dir(self) -> Path:
        """Where registered owners' volumes are allocated."""
        return self.root / "volumes"

    def owner_root(self, owner_id: UUID7) -> Path:
        """Where one registered owner's volumes live on the host."""
        return self.volumes_dir / str(owner_id)

    def slot(self, owner_id: UUID7, usage: VolumeUsage) -> Path:
        """Where an owner's one volume of this kind lives.

        Fixed by owner and kind, so a sandbox can be told where it is before the
        volume's row exists.
        """
        root = self.owner_root(owner_id)
        if usage in get_args(HabitatUsage):
            return root / PROFILE_DIRECTORY / usage
        return root / usage

    def get(self, path: Path) -> HostDirectory:
        """Reuse one lock and use count for every reference to this directory.

        A relative path is one a row recorded beneath the root.
        """
        path = self.root / path
        if path not in self.directories:
            self.directories[path] = HostDirectory(
                path, root=self.root if path.is_relative_to(self.root) else None
            )
        return self.directories[path]

    def temporary(self, thread_id: UUID7) -> HostDirectory:
        """An unregistered chat's stable temporary location, without a volume row."""
        return self.get(
            (
                Path(tempfile.gettempdir()) / "octomate-unregistered" / str(thread_id)
            ).resolve()
        )
