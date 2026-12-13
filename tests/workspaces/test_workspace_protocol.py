"""REH channel shapes, native behavior, and connection-owned resources."""

from unittest.mock import AsyncMock

import pytest
from pydantic_ai.workspaces import WorkspaceUnavailableError

from octomate.habitat.base import HabitatError
from octomate.habitat.reh.client import RehCallError, RehError, RehFailure
from octomate.habitat.reh.filesystem import OpenOptions, RemoteFileSystem
from octomate.workspaces import workspace_failure
from tests.workspaces.test_workspace_files import WorkspaceClient, receive, send
from tests.workspaces.test_workspace_files import workspace_client as workspace_client


@pytest.mark.parametrize("workspace_client", ["native"], indirect=True)
async def test_read_only_handles_and_cross_connection_isolation(
    workspace_client: WorkspaceClient,
) -> None:
    c = workspace_client
    (c.root / "file").write_bytes(b"original")
    c.principal.scopes = ["api:read"]
    with c.http, c.http.websocket_connect(c.url) as first:
        assert receive(first) == ([200], None)
        send(first, 1, "open", [c.resource("file"), {"create": False}])
        header, descriptor = receive(first)
        assert header == [201, 1]
        assert isinstance(descriptor, int)
        with c.http.websocket_connect(c.url) as second:
            assert receive(second) == ([200], None)
            send(second, 1, "read", [descriptor, 0, 8])
            header, error = receive(second)
            assert header == [202, 1]
            assert isinstance(error, dict)
            assert error["name"] == "NoPermissions (FileSystemError)"
        send(first, 2, "open", [c.resource("file"), {"create": True}])
        assert receive(first)[0] == [202, 2]
        send(first, 3, "read", [descriptor, 0, 8])
        assert receive(first) == ([201, 3], [b"original", 8])
    assert (c.root / "file").read_bytes() == b"original"


@pytest.mark.parametrize("workspace_client", ["native", "remote"], indirect=True)
async def test_standard_uri_options_and_missing_error(
    workspace_client: WorkspaceClient,
) -> None:
    c = workspace_client
    with c.http.websocket_connect(c.url) as socket:
        assert receive(socket) == ([200], None)
        send(
            socket,
            1,
            "readFile",
            [
                {
                    **c.resource("missing"),
                    "$mid": 1,
                    "external": "ignored",
                    "fsPath": "/ignored",
                },
                {"atomic": True},
            ],
        )
        header, error = receive(socket)
        assert header == [202, 1]
        assert isinstance(error, dict)
        assert error["name"] == "EntryNotFound (FileSystemError)"
        assert str(c.root) not in str(error)


@pytest.mark.parametrize("workspace_client", ["native"], indirect=True)
async def test_symlink_metadata_and_disconnect_closes_handles(
    workspace_client: WorkspaceClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = workspace_client
    (c.root / "file").write_bytes(b"data")
    (c.root / "file").chmod(0o555)
    (c.root / "link").symlink_to("file")
    opened: list[int] = []
    original = RemoteFileSystem.open

    async def open_file(self: RemoteFileSystem, path: str, options: OpenOptions) -> int:
        descriptor = await original(self, path, options)
        opened.append(descriptor)
        return descriptor

    monkeypatch.setattr(RemoteFileSystem, "open", open_file)
    with c.http.websocket_connect(c.url) as socket:
        assert receive(socket) == ([200], None)
        send(socket, 1, "stat", [c.resource("link")])
        header, info = receive(socket)
        assert header == [201, 1]
        assert isinstance(info, dict)
        assert info["type"] == 65
        assert info["permissions"] == 6
        send(socket, 2, "readdir", [c.resource()])
        _, entries = receive(socket)
        assert isinstance(entries, list)
        assert ["link", 65] in entries
        send(socket, 3, "open", [c.resource("file"), {"create": False}])
        assert receive(socket)[0] == [201, 3]
    assert len(opened) == 1
    habitat = c.manager.residences[c.user.id].habitat
    rpc = await habitat.rpc()
    assert isinstance(rpc.call, AsyncMock)
    rpc.call.assert_any_await("remoteFilesystem", "close", [opened[0]])


@pytest.mark.parametrize(
    "error",
    [
        FileNotFoundError("secret"),
        PermissionError("secret"),
        WorkspaceUnavailableError("secret"),
        HabitatError("secret"),
        RehError("secret"),
        TimeoutError("secret"),
    ],
)
def test_error_codes_do_not_expose_diagnostics(error: Exception) -> None:
    failure = workspace_failure(error)
    assert failure["name"] in {
        "EntryNotFound (FileSystemError)",
        "NoPermissions (FileSystemError)",
        "Unavailable (FileSystemError)",
    }
    assert "secret" not in str(failure)


def test_wrapped_filesystem_error_retains_upstream_code() -> None:
    original = RehCallError(
        RehFailure(name="EntryWriteLocked (FileSystemError)", message="secret path")
    )
    wrapped = PermissionError("secret path")
    wrapped.__cause__ = original
    assert workspace_failure(wrapped) == {
        "name": "EntryWriteLocked (FileSystemError)",
        "code": "EntryWriteLocked",
        "message": "EntryWriteLocked",
    }
