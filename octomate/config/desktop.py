"""Local Octomate Desktop host integration configuration."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class DesktopConfig(BaseModel, extra="forbid"):
    """Expose Desktop-only management routes and local host settings."""

    type: Literal["desktop"] = "desktop"
    enabled: bool = Field(
        default=True,
        description="Mount Desktop-only management routes under `/api/desktop`.",
    )
