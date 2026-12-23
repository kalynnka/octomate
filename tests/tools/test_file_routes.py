"""File uploads and metadata access use the authenticated owner's storage scope."""

import asyncio
from collections.abc import AsyncIterator
from io import BytesIO
from pathlib import Path
from urllib.parse import unquote
from uuid import UUID

import httpx2
import opendal
import pytest
from fastapi import UploadFile
from PIL import Image
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import AttachmentConfig, OctomateConfig
from octomate.database import async_session
from octomate.schemas.files import File
from octomate.schemas.user import User
from tests.channels.trunkline.test_oauth import NativeConnection
from tests.channels.trunkline.test_oauth import connected as connected
from tests.support.users import a_user, auth_config


@pytest.fixture
async def browser(
    in_memory_engine: AsyncEngine, tmp_path: Path, request: pytest.FixtureRequest
) -> AsyncIterator[tuple[Octomate, User, httpx2.AsyncClient]]:
    app = Octomate(
        config=OctomateConfig(
            auth=auth_config(),
            attachments=AttachmentConfig.model_validate(getattr(request, "param", {})),
        )
    )
    app.files.storage = opendal.AsyncOperator("fs", root=str(tmp_path / "files"))
    assert app.auth is not None
    user = User(
        username="alice",
        password_hash=await app.auth.hash_password(
            SecretStr("correct horse battery staple")
        ),
    )
    async with async_session() as session:
        session.add(user)
        await session.commit()
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url="http://octomate",
        headers={"X-Octomate-Request": "1"},
    ) as client:
        login = await client.post(
            "/api/auth/login",
            json={"username": "alice", "password": "correct horse battery staple"},
        )
        assert login.status_code == 204
        yield app, user, client


@pytest.mark.parametrize(
    "browser", [{"max_files_per_message": 3, "max_file_size": "2MiB"}], indirect=True
)
async def test_composer_limits_follow_the_operator_settings(
    browser: tuple[Octomate, User, httpx2.AsyncClient],
) -> None:
    _, _, client = browser
    response = await client.get("/api/files/limits")
    assert response.status_code == 200
    assert response.json() == {"max_files_per_message": 3, "max_file_size": 2 * 1024**2}
    client.cookies.clear()
    assert (await client.get("/api/files/limits")).status_code == 401


@pytest.mark.parametrize(
    ("name", "media_type", "data", "expected_type"),
    [
        ("image.png", "image/png", bytes(range(256)), "application/octet-stream"),
        ("notes.txt", "text/plain; charset=utf-8", "你好".encode(), "text/plain"),
        ("report.pdf", "application/pdf", b"plain text", "application/octet-stream"),
        ("empty.bin", "application/octet-stream", b"", "application/octet-stream"),
        ("报告 final.html", "text/html", b"<html>report</html>", "text/html"),
    ],
    ids=["image", "text", "pdf", "empty", "unicode-filename"],
)
async def test_upload_and_metadata_preserve_bytes_without_exposing_storage(
    browser: tuple[Octomate, User, httpx2.AsyncClient],
    name: str,
    media_type: str,
    data: bytes,
    expected_type: str,
) -> None:
    app, user, client = browser
    other = await a_user("other")
    response = await client.post(
        "/api/files",
        files={"file": (name, data, media_type)},
        data={"owner_id": str(other.id)},
    )
    assert response.status_code == 201, response.text
    assert response.headers["cache-control"] == "no-store"
    info = response.json()
    assert set(info) == {
        "id",
        "name",
        "media_type",
        "size",
        "created_at",
        "thumbnail_id",
    }
    assert info["thumbnail_id"] is None
    file_id = UUID(info["id"])
    assert info["name"] == name
    assert info["media_type"] == expected_type
    assert info["size"] == len(data)
    assert await app.files.read(file_id, owner_id=user.id) == data
    with pytest.raises(FileNotFoundError):
        await app.files.get(file_id, owner_id=other.id)
    metadata = await client.get(f"/api/files/{file_id}")
    assert metadata.status_code == 200
    assert metadata.headers["cache-control"] == "no-store"
    assert metadata.json() == response.json()
    content = await client.get(f"/api/files/{file_id}/content")
    assert content.status_code == 200
    assert content.content == data
    assert content.headers["content-type"].split(";")[0] == info["media_type"]
    assert content.headers["content-length"] == str(len(data))
    assert content.headers["cache-control"] == "no-store"
    assert content.headers["x-content-type-options"] == "nosniff"
    disposition = content.headers["content-disposition"]
    assert disposition.startswith("attachment; filename*=UTF-8''")
    assert unquote(disposition.split("''", 1)[1]) == name


@pytest.mark.parametrize("browser", [{"generate_thumbnails": False}, {}], indirect=True)
async def test_image_signature_overrides_conflicting_mime_and_extension(
    browser: tuple[Octomate, User, httpx2.AsyncClient],
) -> None:
    app, _, client = browser
    source = BytesIO()
    Image.new("RGB", (20, 10)).save(source, "JPEG")
    response = await client.post(
        "/api/files", files={"file": ("picture.gif", source.getvalue(), "image/png")}
    )
    assert response.status_code == 201
    info = response.json()
    assert info["name"] == "picture.gif"
    assert info["media_type"] == "image/jpeg"
    assert (
        info["thumbnail_id"] is not None
    ) == app.files.attachments.generate_thumbnails
    content = await client.get(f"/api/files/{info['id']}/content")
    assert content.headers["content-type"] == "image/jpeg"
    assert content.content == source.getvalue()


@pytest.mark.parametrize(
    "browser",
    [
        {"max_files_per_message": 1, "max_message_size": 1},
        {"generate_thumbnails": False},
    ],
    indirect=True,
)
@pytest.mark.parametrize("format", ["WEBP", "PNG"])
async def test_upload_uses_supplied_preview_and_reuses_stored_webp(
    browser: tuple[Octomate, User, httpx2.AsyncClient], format: str
) -> None:
    _, _, client = browser
    preview = BytesIO()
    Image.new("RGB", (120, 80), "blue").save(preview, format)
    uploaded = await client.post(
        "/api/files",
        files={
            "file": ("clip.mp4", b"original video", "video/mp4"),
            "thumbnail": ("preview", preview.getvalue(), "application/octet-stream"),
        },
    )
    assert uploaded.status_code == 201, uploaded.text
    original = uploaded.json()
    assert original["media_type"] == "application/octet-stream"
    assert original["thumbnail_id"] is not None
    url = f"/api/files/{original['id']}"
    assert (await client.get(url)).json() == original
    assert (await client.get(f"{url}/content")).content == b"original video"
    thumbnail = f"/api/files/{original['thumbnail_id']}"
    metadata = (await client.get(thumbnail)).json()
    assert metadata["name"] == "clip.webp"
    assert metadata["media_type"] == "image/webp"
    assert metadata["thumbnail_id"] is None
    content = await client.get(f"{thumbnail}/content")
    assert content.status_code == 200
    assert content.headers["content-type"] == "image/webp"
    assert (await client.get(f"{thumbnail}/content")).content == content.content
    if format == "WEBP":
        assert content.content == preview.getvalue()
    with Image.open(BytesIO(content.content)) as image:
        assert image.format == "WEBP"
        assert image.size == (120, 80)


@pytest.mark.parametrize("format", ["PNG", "WEBP"])
async def test_generated_image_thumbnail_is_readable_without_the_original_object(
    browser: tuple[Octomate, User, httpx2.AsyncClient],
    format: str,
) -> None:
    app, user, client = browser
    source = BytesIO()
    Image.new("RGB", (720, 480) if format == "PNG" else (360, 240), "green").save(
        source, format
    )
    response = await client.post(
        "/api/files",
        files={
            "file": (
                f"picture.{format.lower()}",
                source.getvalue(),
                f"Image/{format}; charset=binary",
            )
        },
    )
    assert response.status_code == 201, response.text
    original = await app.files.get(UUID(response.json()["id"]), owner_id=user.id)
    assert original.thumbnail_id is not None
    assert await app.files.read(original.id, owner_id=user.id) == source.getvalue()
    await app.files.storage.delete(original.key)

    metadata = await client.get(f"/api/files/{original.id}")
    assert metadata.json()["thumbnail_id"] == str(original.thumbnail_id)
    content = await client.get(f"/api/files/{original.thumbnail_id}/content")
    assert content.status_code == 200
    if format == "WEBP":
        assert content.content == source.getvalue()
    with Image.open(BytesIO(content.content)) as image:
        assert image.format == "WEBP"
        assert image.size == (360, 240)


@pytest.mark.parametrize("invalid_preview", [False, True])
async def test_upload_generates_first_page_when_preview_is_missing_or_invalid(
    browser: tuple[Octomate, User, httpx2.AsyncClient], invalid_preview: bool
) -> None:
    _, _, client = browser
    pdf = BytesIO()
    Image.new("RGB", (600, 800), "red").save(
        pdf, "PDF", save_all=True, append_images=[Image.new("RGB", (800, 600), "blue")]
    )
    files = {"file": ("report.pdf", pdf.getvalue(), "application/pdf")}
    if invalid_preview:
        files["thumbnail"] = ("bad.webp", b"invalid", "image/webp")
    uploaded = await client.post("/api/files", files=files)
    assert uploaded.status_code == 201, uploaded.text
    info = uploaded.json()
    assert info["thumbnail_id"] is not None
    result = await client.get(f"/api/files/{info['thumbnail_id']}/content")
    with Image.open(BytesIO(result.content)) as image:
        assert image.format == "WEBP"
        assert image.size == (270, 360)
        assert min(image.getchannel("R").tobytes()) > 240
    assert (
        await client.get(f"/api/files/{info['id']}/content")
    ).content == pdf.getvalue()


@pytest.mark.parametrize("suffix", ["", "/content"])
async def test_file_routes_hide_foreign_unowned_and_missing_files(
    browser: tuple[Octomate, User, httpx2.AsyncClient],
    suffix: str,
) -> None:
    app, _, client = browser
    other = await a_user("other")
    ids = [uuid7()]
    for owner_id in (other.id, None):
        stored = await app.files.write(
            UploadFile(BytesIO(b"private"), filename="secret.pdf"),
            owner_id=owner_id,
            thumbnail=UploadFile(BytesIO(b"preview"), filename="secret.webp"),
        )
        assert stored.thumbnail_id is not None
        ids.extend((stored.id, stored.thumbnail_id))
    for file_id in ids:
        response = await client.get(f"/api/files/{file_id}{suffix}")
        assert response.status_code == 404
        assert response.json() == {"detail": "File not found"}


async def test_missing_stored_content_returns_not_found(
    browser: tuple[Octomate, User, httpx2.AsyncClient],
) -> None:
    app, user, client = browser
    stored = await app.files.write(
        UploadFile(BytesIO(b"lost"), filename="lost.txt"), owner_id=user.id
    )
    await app.files.storage.delete(stored.key)
    response = await client.get(f"/api/files/{stored.id}/content")
    assert response.status_code == 404
    assert response.json() == {"detail": "File not found"}


async def test_download_streams_multiple_chunks_without_buffering_the_object(
    browser: tuple[Octomate, User, httpx2.AsyncClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    app, user, client = browser
    data = bytes(range(256)) * 8193
    stored = await app.files.write(
        UploadFile(BytesIO(data), filename="clip.mp4"), owner_id=user.id
    )
    monkeypatch.setattr(
        app.files, "read", lambda *args, **kwargs: pytest.fail("whole file read")
    )
    response = await client.get(f"/api/files/{stored.id}/content")
    assert response.content == data
    assert int(response.headers["content-length"]) == len(data)
    assert not app.files.lock(stored.id).locked()


async def test_download_can_finish_while_another_reader_is_paused(
    browser: tuple[Octomate, User, httpx2.AsyncClient],
) -> None:
    app, user, client = browser
    data = b"shared content"
    stored = await app.files.write(
        UploadFile(BytesIO(data), filename="shared.txt"), owner_id=user.id
    )
    async with app.files.stored(stored.id, owner_id=user.id) as (_, chunks):
        async with asyncio.timeout(3):
            response = await client.get(f"/api/files/{stored.id}/content")
        assert response.content == data
        assert await anext(chunks) == data


async def test_download_filename_is_encoded_for_the_response_header(
    browser: tuple[Octomate, User, httpx2.AsyncClient],
) -> None:
    app, user, client = browser
    name = '报告 "final".txt'
    stored = await app.files.write(
        UploadFile(BytesIO(b"report"), filename=name), owner_id=user.id
    )
    response = await client.get(f"/api/files/{stored.id}/content")
    assert response.status_code == 200
    assert response.content == b"report"
    assert response.headers["content-disposition"] == (
        "attachment; filename*=UTF-8''%E6%8A%A5%E5%91%8A%20%22final%22.txt"
    )


@pytest.mark.parametrize(
    "filename", ["../escape.txt", "/absolute.txt", ".", "..", "图" * 84 + ".txt"]
)
async def test_invalid_filename_is_rejected_before_persistence(
    browser: tuple[Octomate, User, httpx2.AsyncClient], filename: str
) -> None:
    _, _, client = browser
    response = await client.post(
        "/api/files", files={"file": (filename, b"invalid", "text/plain")}
    )
    assert response.status_code == 422
    async with async_session() as session:
        assert await session.list(File) == []


async def test_upload_requires_authentication_and_browser_write_protection(
    browser: tuple[Octomate, User, httpx2.AsyncClient],
) -> None:
    _, _, client = browser
    client.headers.pop("X-Octomate-Request")
    response = await client.post("/api/files", files={"file": ("no.txt", b"no")})
    assert response.status_code == 403
    client.cookies.clear()
    assert (await client.get(f"/api/files/{uuid7()}")).status_code == 401
    assert (await client.get(f"/api/files/{uuid7()}/content")).status_code == 401
    response = await client.post("/api/files", files={"file": ("no.txt", b"no")})
    assert response.status_code == 401
    async with async_session() as session:
        assert await session.list(File) == []


@pytest.mark.parametrize(
    ("content_type", "status"),
    [("application/json", 415), ("multipart/form-data; boundary=incomplete", 400)],
)
async def test_upload_requires_complete_multipart_form(
    browser: tuple[Octomate, User, httpx2.AsyncClient], content_type: str, status: int
) -> None:
    _, _, client = browser
    response = await client.post(
        "/api/files",
        content=b'--incomplete\r\nContent-Disposition: form-data; name="file"; filename="a"\r\n\r\npartial',
        headers={"content-type": content_type},
    )
    assert response.status_code == status


@pytest.mark.parametrize("browser", [{"max_file_size": 3}], indirect=True)
@pytest.mark.parametrize("oversized", ["file", "thumbnail"])
async def test_upload_rejects_over_limit_parts_before_storage(
    browser: tuple[Octomate, User, httpx2.AsyncClient],
    oversized: str,
) -> None:
    _, _, client = browser
    response = await client.post(
        "/api/files",
        files={
            "file": ("clip.mp4", b"1234" if oversized == "file" else b"123"),
            "thumbnail": ("preview", b"1234" if oversized == "thumbnail" else b"123"),
        },
    )
    assert response.status_code == 413
    async with async_session() as session:
        assert not await session.list(File)


@pytest.mark.parametrize(
    "browser",
    [{"max_http_body_size": 256, "max_file_size": 4, "max_message_size": 4}],
    indirect=True,
)
@pytest.mark.parametrize("extra", [0, 1])
async def test_chunked_upload_counts_body_including_framing(
    browser: tuple[Octomate, User, httpx2.AsyncClient], extra: int
) -> None:
    app, _, client = browser
    request = client.build_request(
        "POST", "/api/files", files={"file": ("sample", b"1234")}
    )
    body = (await request.aread()).ljust(
        app.files.attachments.max_http_body_size + extra, b" "
    )

    async def chunks() -> AsyncIterator[bytes]:
        for index in range(0, len(body), 9):
            yield body[index : index + 9]

    response = await client.post(
        "/api/files",
        content=chunks(),
        headers={"Content-Type": request.headers["content-type"]},
    )
    assert response.status_code == (413 if extra else 201), response.text
    async with async_session() as session:
        assert await session.count(File) == 1 - extra


async def test_upload_rejection_precedes_body_and_cancellation_discards_partial_file(
    browser: tuple[Octomate, User, httpx2.AsyncClient],
) -> None:
    app, _, client = browser
    headers = {"content-type": "multipart/form-data; boundary=boundary"}
    reading = asyncio.Event()

    async def paused() -> AsyncIterator[bytes]:
        yield b'--boundary\r\nContent-Disposition: form-data; name="file"; filename="a"\r\n\r\npartial'
        reading.set()
        await asyncio.Event().wait()

    async def unexpected() -> AsyncIterator[bytes]:
        pytest.fail("refused upload read the body")
        yield b""

    oversized = await client.post(
        "/api/files",
        content=unexpected(),
        headers={
            **headers,
            "content-length": str(app.files.attachments.max_http_body_size + 1),
        },
    )
    assert oversized.status_code == 413
    pending = asyncio.create_task(
        client.post("/api/files", content=paused(), headers=headers)
    )
    try:
        await asyncio.wait_for(reading.wait(), timeout=5)
        accepted = await client.post("/api/files", files={"file": ("ok", b"complete")})
        assert accepted.status_code == 201
    finally:
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    client.cookies.clear()
    anonymous = await client.post("/api/files", content=unexpected(), headers=headers)
    assert anonymous.status_code == 401
    async with async_session() as session:
        assert await session.count(File) == 1


@pytest.mark.parametrize(
    "connected", ["api:read", "api:write", "api:read api:write"], indirect=True
)
async def test_file_routes_apply_oauth_permissions(
    connected: NativeConnection, tmp_path: Path
) -> None:
    connected.server.files.storage = opendal.AsyncOperator("fs", root=str(tmp_path))
    stored = await connected.server.files.write(
        UploadFile(BytesIO(b"owned"), filename="owned.txt"),
        owner_id=connected.user_id,
    )
    assert connected.tokens.scope is not None
    scopes = connected.tokens.scope.split()
    response = await connected.client.get(f"/api/files/{stored.id}")
    assert response.status_code == (200 if "api:read" in scopes else 403)
    content = await connected.client.get(f"/api/files/{stored.id}/content")
    assert content.status_code == (200 if "api:read" in scopes else 403)
    if content.status_code == 200:
        assert content.content == b"owned"
    response = await connected.client.post(
        "/api/files", files={"file": ("upload.txt", b"uploaded")}
    )
    assert response.status_code == (201 if "api:write" in scopes else 403)
    if response.status_code == 201:
        file_id = UUID(response.json()["id"])
        assert (
            await connected.server.files.read(file_id, owner_id=connected.user_id)
            == b"uploaded"
        )
