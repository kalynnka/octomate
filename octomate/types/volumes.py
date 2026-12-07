"""Logical volume behavior and application usage."""

from __future__ import annotations

from typing import Literal

VolumeUsage = Literal["tree", "memory", "environments", "attachments", "home"]
