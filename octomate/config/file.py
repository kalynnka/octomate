"""Settings for managed file storage."""

from datetime import timedelta

from pydantic import BaseModel, ConfigDict, Field


class FileConfig(BaseModel):
    """Retention of files in managed storage."""

    model_config = ConfigDict(extra="forbid")

    retention: timedelta = Field(
        default=timedelta(days=30),
        gt=timedelta(0),
        description="How long to keep an unreferenced upload or superseded transcript before cleanup.",
    )
