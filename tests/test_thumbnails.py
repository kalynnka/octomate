"""Attachment previews exercised with in-memory media."""

import asyncio
import socket
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

import av
import pytest
from anyio.abc import Process
from PIL import Image
from PIL.WebPImagePlugin import WebPImageFile

from octomate.thumbnails import THUMBNAIL_LIMITER, thumbnail
from octomate.types.files import detect_media_type
from octomate.utils import sandboxed_python


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\x89PNG\r\n\x1a\n",
        b"GIFTS for the team",
        b"BMW parts catalog",
        rb"\377\330\377 in a string",
        b"%PDF is a prefix",
        b"PK\x03\x04" + bytes(32),
    ],
)
def test_unrecognized_media_is_not_selected_for_processing(data: bytes) -> None:
    assert detect_media_type(data) is None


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

    async def hold_worker(data: bytes, kind: str, preview: bytes) -> bytes:
        started.put_nowait(data)
        await release.wait()
        return data

    monkeypatch.setattr("octomate.thumbnails.convert", hold_worker)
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


async def test_worker_cannot_read_service_data_or_connect_to_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SERVICE_TOKEN", "private")
    secret = tmp_path / "secret"
    secret.write_text("private")
    script = tmp_path / "worker.py"
    script.write_text("""
import os, socket, sys
from pathlib import Path
assert "SERVICE_TOKEN" not in os.environ
try:
    Path(__file__).with_name("secret").read_bytes()
except (PermissionError, FileNotFoundError):
    pass
else:
    raise RuntimeError("service data visible")
try:
    socket.create_connection(("127.0.0.1", int(sys.stdin.read())), timeout=1)
except OSError:
    print("isolated")
""")
    monkeypatch.setattr("octomate.thumbnails.WORKER", script)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = str(listener.getsockname()[1]).encode()
        assert await thumbnail(port, "image/png") == b"isolated\n"


@pytest.mark.parametrize("limit", ["MAX_INPUT", "MAX_OUTPUT"])
async def test_worker_rejects_excess_bytes(
    monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    source = BytesIO()
    Image.new("RGB", (20, 20)).save(source, "PNG")
    monkeypatch.setattr(f"octomate.thumbnails.{limit}", 16)
    assert await thumbnail(source.getvalue(), "image/png") is None


async def test_dimension_limit_applies_to_supplied_stills_and_originals() -> None:
    source = BytesIO()
    Image.new("RGB", (16_385, 1)).save(source, "PNG")
    assert await thumbnail(None, "video/mp4", preview=source.getvalue()) is None
    assert await thumbnail(source.getvalue(), "image/png") is None


@pytest.mark.parametrize(
    "worker", ["raise SystemExit(1)", "import time; time.sleep(30)"]
)
async def test_failed_worker_releases_capacity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker: str
) -> None:
    script = tmp_path / "worker.py"
    script.write_text(worker)
    monkeypatch.setattr("octomate.thumbnails.WORKER", script)
    monkeypatch.setattr("octomate.thumbnails.TIMEOUT", 1)
    async with asyncio.timeout(5):
        assert await thumbnail(b"original", "image/png") is None
    assert THUMBNAIL_LIMITER.borrowed_tokens == 0


async def test_cancellation_reaps_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    started: asyncio.Future[Process] = asyncio.get_running_loop().create_future()

    async def wait_for_input(process: Process, source: BytesIO, preview: bytes) -> None:
        started.set_result(process)
        await asyncio.Event().wait()

    monkeypatch.setattr("octomate.thumbnails.exchange", wait_for_input)
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        job = tasks.create_task(thumbnail(b"original", "image/png"))
        process = await started
        job.cancel()
    assert job.cancelled()
    assert process.returncode is not None
    assert THUMBNAIL_LIMITER.borrowed_tokens == 0


@pytest.mark.parametrize("format", ["JPEG", "PNG", "WEBP", "AVIF", "BMP", "TIFF"])
async def test_image_fits_long_edge(format: str) -> None:
    source = BytesIO()
    Image.new("RGB", (800, 600), "red").save(source, format)
    assert detect_media_type(source.getvalue()) == f"image/{format.lower()}"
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
    assert detect_media_type(source.getvalue()) == f"image/{format.lower()}"
    image = decode(await thumbnail(source.getvalue(), f"image/{format.lower()}"))
    assert image.size == (64, 48)
    assert min(image.getchannel("R").tobytes()) > 240


async def test_supplied_thumbnail_is_normalized_without_opening_original() -> None:
    preview = BytesIO()
    Image.new("RGBA", (400, 800), (20, 30, 40, 128)).save(preview, "PNG")
    original = BytesIO()
    original.close()
    result = await thumbnail(original, "video/mp4", preview=preview.getvalue())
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


async def test_invalid_preview_falls_back_to_first_pdf_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = Mock(wraps=sandboxed_python)
    monkeypatch.setattr("octomate.thumbnails.sandboxed_python", sandbox)
    source = BytesIO()
    Image.new("RGB", (600, 800), "red").save(
        source,
        "PDF",
        save_all=True,
        append_images=[Image.new("RGB", (800, 600), "blue")],
    )
    assert detect_media_type(source.getvalue()) == "application/pdf"
    result = await thumbnail(source.getvalue(), "application/pdf", preview=b"corrupt")
    sandbox.assert_called_once()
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

    assert detect_media_type(source.getvalue()) == media_type
    image = decode(await thumbnail(source.getvalue(), media_type))
    assert image.size == ((200, 360) if rotation else (360, 200))
    assert min(image.getchannel("R").tobytes()) > 240


@pytest.mark.parametrize(
    "media_type", ["image/png", "video/mp4", "application/pdf", "text/plain"]
)
async def test_unrenderable_attachment_has_no_preview(media_type: str) -> None:
    assert await thumbnail(b"invalid", media_type) is None
