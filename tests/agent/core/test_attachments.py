"""Stored attachments are prepared in the receiving harness's invocation."""

import asyncio
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from uuid import UUID

import pytest
from fastapi import UploadFile
from pydantic_ai import BinaryContent
from pydantic_ai.capabilities import Toolset
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.toolsets import ApprovalRequiredToolset
from pydantic_ai_harness.file_system import FileSystemToolset
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.habitat.sbx import SbxHabitat
from octomate.managers.files import FileManager
from octomate.managers.invocation import Invocation, RunInterrupted
from octomate.managers.thread import ThreadManager
from octomate.managers.user import UserManager
from octomate.nerve import Nerve
from octomate.schemas.files import FileVariant, MaterializedFile
from tentacles.inkling import InklingTentacle
from tentacles.inkling.workspace import HabitatWorkspaceBackend
from tests.agent.inkling.test_project_context import Scripted
from tests.managers.test_file_materialization import destination as destination
from tests.managers.test_file_materialization import files as files
from tests.managers.test_file_materialization import stored as stored
from tests.support.agents import inkling_config
from tests.support.managers import a_thread_manager
from tests.support.users import a_user


@pytest.fixture
def threads(files: FileManager) -> ThreadManager:
    return a_thread_manager(files=files, users=UserManager(), nerve=Nerve())


async def test_core_materializes_images_and_delivers_them_inline(
    files: FileManager,
    threads: ThreadManager,
    destination: tuple[Invocation, Path],
    stored: FileVariant,
) -> None:
    invocation, attachments = destination
    files.config.max_files_per_message = 1
    prompt = await threads.prepare_prompt(
        "describe", [stored.id, stored.id], invocation=invocation
    )
    assert isinstance(prompt, list)
    copied = list(attachments.glob("*/*/*"))
    assert len(copied) == 1
    assert copied[0].read_bytes() == bytes(range(256)) * 1024
    assert invocation.workspace.storage.attachments is not None
    expected = invocation.habitat.path(
        invocation.workspace.storage.attachments
    ) / copied[0].relative_to(attachments)
    assert prompt == [
        "describe",
        f"Attachment {stored.name} ({stored.media_type}): {expected}",
        BinaryContent(data=bytes(range(256)) * 1024, media_type="image/png"),
    ]
    assert expected.parent.parent == invocation.attachments
    assert invocation.attachments in invocation.writable_dirs
    copied[0].write_bytes(b"edited image")
    assert await files.read(stored.id, owner_id=invocation.owner_id) == (
        bytes(range(256)) * 1024
    )
    assert not invocation.workspace.storage.attachments.path.exists()
    assert (
        await threads.prepare_prompt(None, [stored.id], invocation=invocation) is None
    )
    assert list(attachments.glob("*/*/*")) == copied


async def test_prompt_keeps_text_without_materializing_excess_attachments(
    files: FileManager, threads: ThreadManager, destination: tuple[Invocation, Path]
) -> None:
    invocation, attachments = destination
    assert files.config.max_files_per_message == 16
    prompt = await threads.prepare_prompt(
        "read", [uuid7() for _ in range(17)], invocation=invocation
    )
    assert prompt == "read"
    assert not list(attachments.iterdir())


async def test_prompt_prepares_files_concurrently_in_first_mention_order(
    files: FileManager,
    threads: ThreadManager,
    destination: tuple[Invocation, Path],
    stored: FileVariant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invocation, attachments = destination
    files.config.max_files_per_message = 2
    document = await files.write(
        UploadFile(BytesIO(b"document"), filename="notes.txt"),
        owner_id=invocation.owner_id,
    )
    materialize = files.materialize
    document_ready = asyncio.Event()

    async def document_first(
        file_id: UUID, *, invocation: Invocation
    ) -> MaterializedFile:
        if file_id == stored.id:
            await document_ready.wait()
        result = await materialize(file_id, invocation=invocation)
        if file_id == document.id:
            document_ready.set()
        return result

    monkeypatch.setattr(files, "materialize", document_first)
    async with asyncio.timeout(5):
        prompt = await threads.prepare_prompt(
            "read", [stored.id, document.id, stored.id], invocation=invocation
        )
    assert isinstance(prompt, list)
    assert len(prompt) == 4
    assert prompt[0] == "read"
    assert isinstance(prompt[1], str)
    assert prompt[1].startswith("Attachment diagram.png ")
    assert isinstance(prompt[2], BinaryContent)
    assert prompt[2].identifier == str(stored.id)
    assert isinstance(prompt[3], str)
    assert prompt[3].startswith("Attachment notes.txt ")
    assert len(list(attachments.glob("*/*/*"))) == 2


async def test_prompt_propagates_interruption_across_attachment_tasks(
    threads: ThreadManager, destination: tuple[Invocation, Path]
) -> None:
    invocation, _ = destination
    await invocation.interruption.request()
    with pytest.raises(RunInterrupted):
        await threads.prepare_prompt("read", [uuid7(), uuid7()], invocation=invocation)


async def test_filesystem_delivery_resolves_the_path_inside_the_habitat(
    files: FileManager,
    threads: ThreadManager,
    destination: tuple[Invocation, Path],
) -> None:
    invocation, attachments = destination
    document = await files.write(
        UploadFile(BytesIO(b"document"), filename="document.txt"),
        owner_id=invocation.owner_id,
    )
    prompt = await threads.prepare_prompt("read", [document.id], invocation=invocation)
    assert isinstance(prompt, list)
    content = prompt[1]
    assert isinstance(content, str)
    copied = list(attachments.glob("*/*/*"))
    assert len(copied) == 1
    assert copied[0].read_bytes() == b"document"
    assert invocation.workspace.storage.attachments is not None
    expected = invocation.habitat.path(
        invocation.workspace.storage.attachments
    ) / copied[0].relative_to(attachments)
    assert content == f"Attachment {document.name} ({document.media_type}): {expected}"
    assert not invocation.workspace.storage.attachments.path.exists()


async def test_attachment_ids_do_not_grant_access_to_another_owner(
    files: FileManager,
    threads: ThreadManager,
    destination: tuple[Invocation, Path],
    stored: FileVariant,
) -> None:
    invocation, attachments = destination
    other = await a_user("other")
    foreign = await files.write(
        UploadFile(BytesIO(b"private"), filename="private.txt"), owner_id=other.id
    )
    with pytest.raises(FileNotFoundError):
        await threads.prepare_prompt("read", [foreign.id], invocation=invocation)
    assert not list(attachments.iterdir())


async def test_inkling_file_tools_edit_only_the_owning_threads_attachments(
    files: FileManager,
    threads: ThreadManager,
    destination: tuple[Invocation, Path],
) -> None:
    invocation, attachments = destination
    project = (
        attachments.parents[1] / str(invocation.cwd).removeprefix("/")
        if isinstance(invocation.habitat, SbxHabitat)
        else Path(invocation.cwd)
    )
    project.mkdir(parents=True)
    document = await files.write(
        UploadFile(BytesIO(b"attachment contents"), filename="notes.txt"),
        owner_id=invocation.owner_id,
    )
    prompt = await threads.prepare_prompt("read", [document.id], invocation=invocation)
    assert isinstance(prompt, list)
    assert isinstance(prompt[1], str)
    path = prompt[1].split(": ", 1)[1]
    host = Octomate()
    tentacle = InklingTentacle(
        "inkling",
        host,
        config=inkling_config("scripted"),
        agent=Scripted().agent(),
        deps=host.managers,
    )
    assert invocation.workspace.storage.attachments is not None
    attachments_root = invocation.habitat.path(invocation.workspace.storage.attachments)
    foreign = attachments / str(uuid7()) / "secret.txt"
    foreign.parent.mkdir(parents=True)
    foreign.write_text("other thread")
    (project / "escape").symlink_to(foreign.relative_to(project, walk_up=True))
    (project / "attachment").symlink_to(
        next(attachments.glob("*/*/notes.txt")).relative_to(project, walk_up=True)
    )
    (project / ".env").write_text("workspace settings")
    for turn, current in enumerate((invocation, replace(invocation, id=uuid7()))):
        capability = tentacle.workspace_capabilities(current)[2]
        assert isinstance(capability, Toolset)
        assert isinstance(capability.toolset, ApprovalRequiredToolset)
        tools = capability.toolset.wrapped
        assert isinstance(tools, FileSystemToolset)
        backend = HabitatWorkspaceBackend(current)
        expected = "attachment contents" if turn == 0 else "edited attachment"
        assert expected in await tools.read_file(path, workspace=backend)
        for target in (path, str(current.cwd / "attachment")):
            await tools.write_file(target, "working attachment", workspace=backend)
            await tools.edit_file(target, "working", "edited", workspace=backend)
            assert "edited attachment" in await tools.read_file(
                target, workspace=backend
            )
        await tools.create_directory(
            str(Path(path).parent / f"new-{turn}"), workspace=backend
        )
        for target in (
            str(attachments_root / foreign.relative_to(attachments)),
            str(attachments_root / "unrelated.txt"),
            str(current.cwd / "escape"),
        ):
            with pytest.raises(ModelRetry, match="allowed pattern"):
                await tools.read_file(target, workspace=backend)
        await tools.write_file(
            str(current.cwd / ".env"), "updated settings", workspace=backend
        )
        assert (project / ".env").read_text() == "updated settings"
        await tools.write_file(
            "project.txt", "project remains writable", workspace=backend
        )
        assert (project / "project.txt").read_text() == "project remains writable"
    assert (
        await files.read(document.id, owner_id=invocation.owner_id)
        == b"attachment contents"
    )
