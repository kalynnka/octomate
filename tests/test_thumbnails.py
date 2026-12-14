"""Attachment previews exercised with in-memory media."""

import asyncio
from io import BytesIO

import av
import pytest
from anyio import from_thread
from PIL import Image
from PIL.WebPImagePlugin import WebPImageFile

from octomate.thumbnails import THUMBNAIL_LIMITER, thumbnail


def decode(data: bytes | None) -> Image.Image:
    assert data is not None
    with Image.open(BytesIO(data)) as image:
        assert isinstance(image, WebPImageFile)
        assert not image.is_animated
        assert not image.getexif()
        assert "icc_profile" not in image.info
        assert "xmp" not in image.info
        return image.copy()


async def test_thumbnail_waits_when_all_workers_are_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Queue[bytes]()
    release = asyncio.Event()

    def hold_worker(data: bytes) -> bytes:
        from_thread.run_sync(started.put_nowait, data)
        from_thread.run(release.wait)
        return data

    monkeypatch.setattr("octomate.thumbnails.image_thumbnail", hold_worker)
    limit = int(THUMBNAIL_LIMITER.total_tokens)
    inputs = [bytes([i]) for i in range(limit + 1)]
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        jobs = [tasks.create_task(thumbnail(data, "image/png")) for data in inputs]
        try:
            for _ in range(limit):
                await started.get()
            assert THUMBNAIL_LIMITER.statistics().tasks_waiting == 1
        finally:
            release.set()
    assert [job.result() for job in jobs] == inputs


@pytest.mark.parametrize("format", ["JPEG", "PNG", "WEBP", "AVIF", "BMP", "TIFF"])
async def test_image_fits_long_edge(format: str) -> None:
    source = BytesIO()
    Image.new("RGB", (800, 600), "red").save(source, format)
    result = await thumbnail(source.getvalue(), f"image/{format.lower()}")
    assert decode(result).size == (360, 270)


async def test_orientation_is_applied_before_dropping_metadata() -> None:
    source = BytesIO()
    exif = Image.Exif()
    exif[274] = 6
    Image.new("RGB", (720, 400)).save(source, "JPEG", exif=exif)
    result = await thumbnail(source.getvalue(), "image/jpeg")
    assert decode(result).size == (200, 360)


async def test_png_transparent_color_survives_resizing() -> None:
    source = BytesIO()
    Image.new("RGB", (720, 400), "red").save(source, "PNG", transparency=(255, 0, 0))
    image = decode(await thumbnail(source.getvalue(), "image/png"))
    assert image.getchannel("A").getextrema() == (0, 0)


@pytest.mark.parametrize("format", ["GIF", "PNG", "WEBP"])
async def test_animation_uses_first_frame(format: str) -> None:
    source = BytesIO()
    Image.new("RGB", (64, 48), "red").save(
        source,
        format,
        save_all=True,
        append_images=[Image.new("RGB", (64, 48), "blue")],
        duration=100,
    )
    image = decode(await thumbnail(source.getvalue(), f"image/{format.lower()}"))
    assert image.size == (64, 48)
    assert min(image.getchannel("R").tobytes()) > 240


async def test_supplied_thumbnail_is_normalized_without_opening_original() -> None:
    preview = BytesIO()
    Image.new("RGBA", (400, 800), (20, 30, 40, 128)).save(preview, "PNG")
    result = await thumbnail(b"unreadable", "video/mp4", preview=preview.getvalue())
    image = decode(result)
    assert image.size == (180, 360)
    assert image.getchannel("A").getextrema() == (128, 128)


async def test_small_webp_is_reused_unless_it_carries_metadata() -> None:
    preview = BytesIO()
    image = Image.new("RGB", (100, 60), "blue")
    image.save(preview, "WEBP", lossless=True)
    supplied = preview.getvalue()
    assert await thumbnail(b"", "application/pdf", preview=supplied) == supplied

    tagged = BytesIO()
    image.save(tagged, "WEBP", xmp=b"private", icc_profile=b"profile")
    result = await thumbnail(b"", "application/pdf", preview=tagged.getvalue())
    assert decode(result).size == image.size


async def test_invalid_preview_falls_back_to_first_pdf_page() -> None:
    source = BytesIO()
    Image.new("RGB", (600, 800), "red").save(
        source,
        "PDF",
        save_all=True,
        append_images=[Image.new("RGB", (800, 600), "blue")],
    )
    result = await thumbnail(source.getvalue(), "application/pdf", preview=b"corrupt")
    image = decode(result)
    assert image.size == (270, 360)
    assert min(image.getchannel("R").tobytes()) > 240


@pytest.mark.parametrize(
    ("format", "media_type", "rotation"),
    [
        ("mp4", "video/mp4", 90),
        ("mov", "video/quicktime", -90),
        ("webm", "video/webm", 0),
        ("matroska", "video/x-matroska", 0),
        ("avi", "video/x-msvideo", 0),
    ],
)
async def test_video_poster_respects_display_rotation(
    format: str, media_type: str, rotation: int
) -> None:
    source = BytesIO()
    with av.open(source, mode="w", format=format) as video:
        stream = video.add_stream("libvpx-vp9" if format == "webm" else "mpeg4", rate=1)
        stream.cctx.width = 720
        stream.cctx.height = 400
        if rotation:
            stream.set_display_rotation(rotation)
        frame = av.VideoFrame.from_image(Image.new("RGB", (720, 400), "red"))
        video.mux(stream.encode(frame))
        video.mux(stream.encode())

    image = decode(await thumbnail(source.getvalue(), media_type))
    assert image.size == ((200, 360) if rotation else (360, 200))
    assert min(image.getchannel("R").tobytes()) > 240


@pytest.mark.parametrize(
    "media_type", ["image/png", "video/mp4", "application/pdf", "text/plain"]
)
async def test_unrenderable_attachment_has_no_preview(media_type: str) -> None:
    assert await thumbnail(b"invalid", media_type) is None
