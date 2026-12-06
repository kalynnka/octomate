"""Stored attachments are prepared in the receiving harness's invocation."""

from io import BytesIO
from pathlib import Path

import pytest
from fastapi import UploadFile
from pydantic_ai import BinaryContent

from octomate.managers.files import FileManager
from octomate.managers.habitat import Invocation
from octomate.managers.thread import ThreadManager
from octomate.managers.user import UserManager
from octomate.nerve import Nerve
from octomate.schemas.files import FileVariant
from tests.managers.test_file_materialization import destination as destination
from tests.managers.test_file_materialization import files as files
from tests.managers.test_file_materialization import stored as stored
from tests.support.managers import a_thread_manager
from tests.support.users import a_user


@pytest.fixture
def threads(files: FileManager) -> ThreadManager:
    return a_thread_manager(files=files, users=UserManager(), nerve=Nerve())


async def test_core_reads_images_without_materialization(
    files: FileManager,
    threads: ThreadManager,
    destination: tuple[Invocation, Path],
    stored: FileVariant,
) -> None:
    invocation, cache = destination
    prompt = await threads.prepare_prompt(
        "describe", [stored.id, stored.id], invocation=invocation
    )
    assert isinstance(prompt, list)
    assert prompt == [
        "describe",
        BinaryContent(data=bytes(range(256)) * 1024, media_type="image/png"),
    ]
    assert not list(cache.iterdir())
    assert (
        await threads.prepare_prompt(None, [stored.id], invocation=invocation) is None
    )


async def test_filesystem_delivery_resolves_the_path_inside_the_habitat(
    files: FileManager,
    threads: ThreadManager,
    destination: tuple[Invocation, Path],
) -> None:
    invocation, cache = destination
    document = await files.write(
        UploadFile(BytesIO(b"document"), filename="document.txt"),
        owner_id=invocation.owner_id,
    )
    prompt = await threads.prepare_prompt("read", [document.id], invocation=invocation)
    assert isinstance(prompt, list)
    content = prompt[1]
    assert isinstance(content, str)
    copied = list(cache.glob("attachments/*/*/*"))
    assert len(copied) == 1
    assert copied[0].read_bytes() == b"document"
    assert invocation.workspace.cache is not None
    expected = invocation.habitat.path(invocation.workspace.cache) / copied[
        0
    ].relative_to(cache)
    assert content == f"Attachment {document.name} ({document.media_type}): {expected}"
    assert not invocation.workspace.cache.path.exists()


async def test_attachment_ids_do_not_grant_access_to_another_owner(
    files: FileManager,
    threads: ThreadManager,
    destination: tuple[Invocation, Path],
    stored: FileVariant,
) -> None:
    invocation, cache = destination
    other = await a_user("other")
    foreign = await files.write(
        UploadFile(BytesIO(b"private"), filename="private.txt"), owner_id=other.id
    )
    with pytest.raises(FileNotFoundError):
        await threads.prepare_prompt("read", [foreign.id], invocation=invocation)
    assert not list(cache.iterdir())
