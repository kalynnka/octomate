"""File storage providers and asynchronous binary streams."""

from collections.abc import Awaitable
from typing import Literal, Protocol

import puremagic

FileProviderName = Literal["filesystem", "s3"]

MEDIA_HEADER_SIZE = 512


def detect_media_type(data: bytes) -> str | None:
    """Recognize supported preview formats without decoding untrusted media."""
    # A signature alone is shorter than even the smallest supported media header.
    if len(data) < 16:
        return None
    try:
        media_type = puremagic.from_string(data[:MEDIA_HEADER_SIZE], mime=True)
    except puremagic.PureError:
        return None
    match media_type:
        case "image/jpeg" if data.startswith(b"\xff\xd8\xff"):
            return media_type
        case "application/pdf" if b"%PDF-" in data[:MEDIA_HEADER_SIZE]:
            return media_type
        case "image/x-ms-bmp":
            # The two-byte BM prefix also matches ordinary text.
            return "image/bmp" if data[6:10] == b"\0" * 4 else None
        case "video/avi":
            return "video/x-msvideo"
        case (
            "image/png"
            | "image/gif"
            | "image/webp"
            | "image/avif"
            | "image/tiff"
            | "video/mp4"
            | "video/quicktime"
            | "video/webm"
            | "video/x-matroska"
        ):
            return media_type
        case _:
            return None


class AsyncFileStream(Protocol):
    """Binary I/O on a file whose lifetime is managed by its opener."""

    def read(self, size: int, /) -> Awaitable[bytes]: ...

    def write(self, data: bytes, /) -> Awaitable[int]: ...
