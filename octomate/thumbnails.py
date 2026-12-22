"""Run attachment decoders outside the service with bounded input and output."""

from __future__ import annotations

import math
import sys
from contextlib import closing, suppress
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

if TYPE_CHECKING:
    from PIL import Image

if TYPE_CHECKING or __name__ != "__main__":
    import asyncio
    import logging

    from anyio import (
        BrokenResourceError,
        CapacityLimiter,
        EndOfStream,
        to_thread,
    )
    from anyio.abc import Process

    from octomate.utils import sandboxed_python

    logger = logging.getLogger(__name__)
    THUMBNAIL_LIMITER = CapacityLimiter(8)

MAX_EDGE = 360
MAX_DIMENSION = 16_384
MAX_PIXELS = 40_000_000
MIB = 1024**2
MAX_INPUT = 100_000_000
MAX_OUTPUT = MIB
TIMEOUT = 10
WORKER = Path(__file__).resolve()


async def exchange(process: Process, source: BinaryIO, preview: bytes) -> bytes | None:
    if process.stdin is None or process.stdout is None:
        raise RuntimeError("Thumbnail subprocess pipes were not created")
    if preview:
        await process.stdin.send(preview)
    # A single status byte lets the sandbox request the original only on failure.
    if not preview or await process.stdout.receive(1) == b"0":
        remaining = MAX_INPUT
        while chunk := await to_thread.run_sync(
            source.read, min(512 * 1024, remaining + 1)
        ):
            remaining -= len(chunk)
            if remaining < 0:
                return None
            await process.stdin.send(chunk)
    await process.stdin.aclose()
    output = bytearray()
    async for chunk in process.stdout:
        if len(output) + len(chunk) > MAX_OUTPUT:
            return None
        output.extend(chunk)
    if await process.wait() != 0:
        raise OSError("Sandboxed thumbnail worker failed")
    return bytes(output) or None


async def convert(data: bytes | BinaryIO, kind: str, preview: bytes) -> bytes | None:
    source = BytesIO(data) if isinstance(data, bytes) else data
    async with sandboxed_python(WORKER, kind, str(len(preview))) as process:
        return await exchange(process, source, preview)


async def thumbnail(
    data: bytes | BinaryIO | None, media_type: str, *, preview: bytes | None = None
) -> bytes | None:
    """Prefer a supplied still and keep the original usable if conversion fails."""
    still = preview if preview and len(preview) <= MAX_OUTPUT else b""
    kind = "pdf" if media_type == "application/pdf" else media_type.partition("/")[0]
    if data is None or kind not in ("image", "video", "pdf"):
        if not still:
            return None
        data, kind, still = still, "image", b""
    try:
        async with THUMBNAIL_LIMITER, asyncio.timeout(TIMEOUT):
            return await convert(data, kind, still)
    except (OSError, BrokenResourceError, EndOfStream):
        logger.warning("Could not generate attachment thumbnail", exc_info=True)
        return None


def limit_resources() -> None:
    import resource

    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CPU, (5, 5))
    budget = 768 * MIB
    if sys.platform == "darwin":
        # Darwin counts the shared cache in the address space. Find the smallest
        # accepted soft limit before adding the decoder's allocation budget.
        low, high = 0, 1024 * 1024
        hard = resource.getrlimit(resource.RLIMIT_AS)[1]
        while high - low > 1:
            mid = (low + high) // 2
            try:
                resource.setrlimit(resource.RLIMIT_AS, (mid * MIB, hard))
            except ValueError:
                low = mid
            else:
                high = mid
        budget += high * MIB
    resource.setrlimit(resource.RLIMIT_AS, (budget, budget))


def allowed_size(width: int, height: int) -> bool:
    return (
        0 < width <= MAX_DIMENSION
        and 0 < height <= MAX_DIMENSION
        and width * height <= MAX_PIXELS
    )


def webp(image: Image.Image) -> bytes:
    from PIL import Image

    image.thumbnail((MAX_EDGE, MAX_EDGE), Image.Resampling.LANCZOS)
    with BytesIO() as output:
        image.save(output, format="WEBP", quality=75)
        return output.getvalue()


def image_thumbnail(data: bytes) -> bytes | None:
    from PIL import Image, ImageOps
    from PIL.WebPImagePlugin import WebPImageFile

    formats = ("JPEG", "PNG", "WEBP", "GIF", "AVIF", "BMP", "TIFF")
    with (
        suppress(OSError, ValueError, SyntaxError, Image.DecompressionBombError),
        Image.open(BytesIO(data), formats=formats) as image,
    ):
        if not allowed_size(*image.size):
            return None
        if (
            isinstance(image, WebPImageFile)
            and not image.is_animated
            and max(image.size) <= MAX_EDGE
            and not image.info.keys() & {"exif", "icc_profile", "xmp"}
        ):
            image.load()
            return data
        ImageOps.exif_transpose(image, in_place=True)
        if image.mode == "P" or "transparency" in image.info:
            return webp(image.convert("RGBA"))
        return webp(image)
    return None


def video_poster(data: bytes) -> bytes | None:
    import av

    options = {
        "format_whitelist": "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi",
        "protocol_whitelist": "none",
    }
    with (
        suppress(av.FFmpegError),
        av.open(BytesIO(data), mode="r", options=options) as video,
    ):
        if not video.streams.video:
            return None
        codec = video.streams.video[0].codec_context
        if not allowed_size(codec.width, codec.height):
            return None
        codec.thread_count = 1
        frame = next(video.decode(video=0), None)
        if frame is None or not allowed_size(frame.width, frame.height):
            return None
        image = frame.to_image()
        if frame.rotation:
            image = image.rotate(frame.rotation, expand=True)
        return webp(image)
    return None


def pdf_first_page(data: bytes) -> bytes | None:
    import pypdfium2 as pdfium

    with suppress(pdfium.PdfiumError), pdfium.PdfDocument(data) as document:
        if not document:
            return None
        page = document[0]
        size = page.get_size()
        if not all(math.isfinite(side) and side > 0 for side in size):
            return None
        scale = min(1, MAX_EDGE / max(size))
        with closing(page.render(scale=scale)) as bitmap:
            image = bitmap.to_pil().copy()
        return webp(image)
    return None


def main() -> None:
    limit_resources()
    kind, preview_size = sys.argv[1], int(sys.argv[2])
    if preview_size:
        supplied = image_thumbnail(sys.stdin.buffer.read(preview_size))
        if supplied:
            sys.stdout.buffer.write(b"1" + supplied)
            return
        sys.stdout.buffer.write(b"0")
        sys.stdout.buffer.flush()

    render = {"image": image_thumbnail, "video": video_poster, "pdf": pdf_first_page}
    with suppress(ValueError, OSError, SyntaxError):
        result = render[kind](sys.stdin.buffer.read())
        if result:
            sys.stdout.buffer.write(result)


if __name__ == "__main__":
    main()
