"""Static frontend hosting configuration for the compiled Trunkline console."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from octomate.config.agents import ConfigPath


class TrunklineConfig(BaseModel, extra="forbid"):
    """Serve the compiled Trunkline web console at `/`."""

    type: Literal["trunkline"] = "trunkline"
    enabled: bool = Field(
        default=True,
        description="Mount the static Trunkline frontend at `/`.",
    )
    static_dir: ConfigPath = Field(
        description=(
            "Directory containing the compiled Trunkline UI, served at /. "
            "Expands ~; relative paths use the server's working directory. "
            "The directory must exist."
        ),
    )
