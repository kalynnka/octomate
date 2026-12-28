"""Logical volume behavior and application usage."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Annotated, Literal

from octomate_protocol.config import HabitatType
from pydantic import AfterValidator

HabitatUsage = HabitatType
VolumeUsage = (
    Literal["tree", "memory", "environments", "attachments", "tmp"] | HabitatUsage
)

PROFILE_DIRECTORY = "profiles"


def validate_protected_path(value: str) -> str:
    path = PurePosixPath(value)
    if path.is_absolute() or not path.parts or ".." in path.parts:
        raise ValueError("Protected paths must be relative to the agent home")
    return value


type ProtectedPath = Annotated[str, AfterValidator(validate_protected_path)]
