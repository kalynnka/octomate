"""Static web frontend hosting configuration."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from octomate.config.agents import ConfigPath


class TrunklineConfig(BaseModel, extra="forbid"):
    """Serve a compiled web app at `/`."""

    type: Literal["web"] = "web"
    enabled: bool = Field(
        default=True,
        description="Mount the static web app at `/`.",
    )
    static_dir: ConfigPath = Field(
        description=(
            "Directory containing the web app build, including index.html, served at /. "
            "Expands ~; relative paths use the server's working directory. "
            "The directory must exist."
        ),
    )
