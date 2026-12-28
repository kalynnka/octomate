"""Settings for managed file storage."""

from datetime import timedelta

from pydantic import BaseModel, ByteSize, ConfigDict, Field, PositiveInt


class FileConfig(BaseModel):
    """File transfer limits, thumbnail generation and managed storage retention."""

    model_config = ConfigDict(extra="forbid")

    max_http_body_size: ByteSize = Field(
        default=ByteSize(210_000_000),
        gt=0,
        description="Maximum upload request size including multipart framing, in bytes.",
    )
    max_file_size: ByteSize = Field(
        default=ByteSize(100_000_000),
        gt=0,
        description="Maximum size in bytes of an incoming attachment or supplied thumbnail. Transcripts and generated files are excluded.",
    )
    max_message_size: ByteSize = Field(
        default=ByteSize(200_000_000),
        gt=0,
        description="Maximum size in bytes of one Base64 payload embedded in a message. Raw files and pre-uploaded references are excluded.",
    )
    max_files_per_message: PositiveInt = Field(
        default=16,
        description="Maximum number of distinct attachments referenced by one message.",
    )
    generate_thumbnails: bool = Field(
        default=True,
        description="Generate thumbnails from original images, videos and PDFs. Chat channels still use platform-provided thumbnails when disabled.",
    )

    unreferenced_retention: timedelta = Field(
        default=timedelta(days=30),
        gt=timedelta(0),
        description="How long to keep an unreferenced upload or superseded transcript before cleanup.",
    )
    transcript_retention: timedelta = Field(
        default=timedelta(days=30),
        gt=timedelta(0),
        description="How long after the last write a current transcript is protected from cleanup with --include-transcripts.",
    )
