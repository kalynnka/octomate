"""Small, static WebP previews for chat attachments."""

from contextlib import closing
from io import SEEK_END, BytesIO
from threading import Lock
from typing import BinaryIO

import av
import pypdfium2 as pdfium
from anyio import CapacityLimiter, to_thread
from PIL import Image, ImageOps
from PIL.WebPImagePlugin import WebPImageFile

MAX_EDGE = 360
THUMBNAIL_LIMITER = CapacityLimiter(8)
PDF_LOCK = Lock()  # PDFium cannot render concurrently, even across documents.


def webp(image: Image.Image) -> bytes:
    image.thumbnail((MAX_EDGE, MAX_EDGE), Image.Resampling.LANCZOS)
    with BytesIO() as output:
        image.save(output, format="WEBP", quality=75)
        return output.getvalue()


def image_thumbnail(data: bytes | BinaryIO) -> bytes | None:
    formats = ("JPEG", "PNG", "WEBP", "GIF", "AVIF", "BMP", "TIFF")
    try:
        with Image.open(
            BytesIO(data) if isinstance(data, bytes) else data, formats=formats
        ) as image:
            if (
                isinstance(image, WebPImageFile)
                and not image.is_animated
                and max(image.size) <= MAX_EDGE
                and not image.info.keys() & {"exif", "icc_profile", "xmp"}
            ):
                image.load()
                if isinstance(data, bytes):
                    return data
                size = data.seek(0, SEEK_END)
                if size <= 1024 * 1024:
                    data.seek(0)
                    return data.read(size)
            ImageOps.exif_transpose(image, in_place=True)
            if image.mode == "P" or "transparency" in image.info:
                return webp(image.convert("RGBA"))
            return webp(image)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None


def video_poster(data: bytes | BinaryIO) -> bytes | None:
    options = {
        "format_whitelist": "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi",
        "protocol_whitelist": "none",
    }
    with av.open(
        BytesIO(data) if isinstance(data, bytes) else data, mode="r", options=options
    ) as video:
        if not video.streams.video:
            return None
        frame = next(video.decode(video=0), None)
        if frame is None:
            return None
        image = frame.to_image()
        if frame.rotation:
            image = image.rotate(frame.rotation, expand=True)
        return webp(image)


def pdf_first_page(data: bytes | BinaryIO) -> bytes | None:
    with PDF_LOCK, pdfium.PdfDocument(data) as document:
        if not document:
            return None
        page = document[0]
        edge = max(page.get_size())
        if edge <= 0:
            return None
        scale = min(1, MAX_EDGE / edge)
        with closing(page.render(scale=scale)) as bitmap:
            image = bitmap.to_pil().copy()
    return webp(image)


def render_thumbnail(
    data: bytes | BinaryIO | None, media_type: str, preview: bytes | None
) -> bytes | None:
    """Prefer a supplied still and keep the original usable if decoding fails."""
    if preview:
        supplied = image_thumbnail(preview)
        if supplied is not None:
            return supplied
    if data is None:
        return None
    try:
        if media_type.startswith("image/"):
            return image_thumbnail(data)
        if media_type.startswith("video/"):
            return video_poster(data)
        if media_type == "application/pdf":
            return pdf_first_page(data)
    except (av.FFmpegError, pdfium.PdfiumError, ValueError, OSError):
        return None
    return None


async def thumbnail(
    data: bytes | BinaryIO | None, media_type: str, *, preview: bytes | None = None
) -> bytes | None:
    """Run preview validation and generation in a single bounded worker slot."""
    return await to_thread.run_sync(
        render_thumbnail, data, media_type, preview, limiter=THUMBNAIL_LIMITER
    )
