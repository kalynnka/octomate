"""Consumer-side REH filesystem conformance shared by native, SRT and SBX checks."""

import hashlib

from pydantic import JsonValue
from starlette.testclient import WebSocketTestSession
from uuid_utils.compat import uuid7

from octomate.habitat.reh.client import encode
from tests.workspaces.test_workspace_files import receive, send


def check_workspace_rpc_protocol(
    socket: WebSocketTestSession, root: dict[str, JsonValue]
) -> None:
    socket.send_bytes(encode({"remoteAuthority": "octomate", "clientId": "renderer"}))
    socket.send_bytes(encode([200]) + encode(None))
    resource = {**root, "$mid": 1, "path": str(root["path"]).rstrip("/") + "/large.bin"}
    send(socket, 1000, "open", [resource, {"create": True}])
    header, descriptor = receive(socket)
    assert header == [201, 1000]
    assert isinstance(descriptor, int)
    block = bytes(range(256)) * 2048
    digest = hashlib.sha256()
    for index in range(34):
        send(
            socket,
            1001 + index,
            "write",
            [descriptor, index * len(block), block, 0, len(block)],
        )
        assert receive(socket) == ([201, 1001 + index], len(block))
        digest.update(block)
    send(socket, 1040, "close", [descriptor])
    assert receive(socket) == ([201, 1040], None)
    send(socket, 1041, "stat", [resource])
    header, info = receive(socket)
    assert header == [201, 1041]
    assert isinstance(info, dict)
    assert info["size"] == 17 * 1024 * 1024
    send(socket, 1042, "readFile", [resource, {"atomic": True}])
    header, error = receive(socket)
    assert header == [202, 1042]
    assert isinstance(error, dict)
    assert error["name"] == "EntryTooLarge (FileSystemError)"
    socket.send_bytes(
        encode([102, 1043, "remoteFilesystem", "readFileStream"])
        + encode([resource, {}])
    )
    streamed = hashlib.sha256()
    total = 0
    while True:
        header, value = receive(socket)
        assert header == [204, 1043]
        if value == "end":
            break
        assert isinstance(value, bytes), value
        streamed.update(value)
        total += len(value)
    assert total == 17 * 1024 * 1024
    assert streamed.digest() == digest.digest()
    socket.send_bytes(encode([103, 1043]) + encode(None))
    send(socket, 1044, "open", [resource, {"create": False}])
    header, descriptor = receive(socket)
    assert header == [201, 1044]
    assert isinstance(descriptor, int)
    send(socket, 1045, "read", [descriptor, 257, 513])
    assert receive(socket) == ([201, 1045], [block[257:770], 513])
    send(socket, 1046, "write", [descriptor, 0, b"denied", 0, 6])
    header, error = receive(socket)
    assert header == [202, 1046]
    assert isinstance(error, dict)
    assert error["name"] == "NoPermissions (FileSystemError)"
    send(socket, 1047, "close", [descriptor])
    assert receive(socket) == ([201, 1047], None)
    send(socket, 1048, "realpath", [resource])
    assert receive(socket) == ([201, 1048], resource["path"])
    small = {**resource, "path": str(root["path"]).rstrip("/") + "/small.txt"}
    send(
        socket,
        1049,
        "writeFile",
        [
            small,
            b"first",
            {"create": True, "overwrite": True, "atomic": {"postfix": ".tmp"}},
        ],
    )
    assert receive(socket) == ([201, 1049], None)
    send(
        socket,
        1050,
        "writeFile",
        [small, b"second", {"create": True, "overwrite": True, "append": True}],
    )
    assert receive(socket) == ([201, 1050], None)
    send(socket, 1051, "readFile", [small, {"atomic": True}])
    assert receive(socket) == ([201, 1051], b"firstsecond")
    session, request = str(uuid7()), str(uuid7())
    socket.send_bytes(
        encode([102, 1100, "remoteFilesystem", "fileChange"]) + encode([session])
    )
    send(
        socket,
        1101,
        "watch",
        [
            session,
            request,
            root,
            {
                "recursive": False,
                "excludes": [],
                "includes": [{"base": root["path"], "pattern": "*.txt"}],
                "filter": 4,
                "correlationId": 17,
            },
        ],
    )
    assert receive(socket) == ([201, 1101], None)
    watched = {**small, "path": str(root["path"]).rstrip("/") + "/watched.txt"}
    send(
        socket,
        1102,
        "writeFile",
        [watched, b"changed", {"create": True, "overwrite": True}],
    )
    changed = replied = False
    for _ in range(10):
        header, value = receive(socket)
        if header == [201, 1102]:
            replied = True
        else:
            assert header == [204, 1100]
            assert isinstance(value, list), value
            changed |= any(
                isinstance(item, dict)
                and item.get("cId") == 17
                and item.get("type") == 1
                and isinstance(changed_resource := item.get("resource"), dict)
                and changed_resource.get("path") == watched["path"]
                for item in value
            )
        if changed and replied:
            break
    assert changed
    assert replied
    send(socket, 1103, "unwatch", [session, request])
    assert receive(socket) == ([201, 1103], None)
    socket.send_bytes(encode([103, 1100]) + encode(None))


def check_workspace_search(
    socket: WebSocketTestSession, root: dict[str, JsonValue]
) -> None:
    socket.send_bytes(
        encode([102, 1203, "workspace", "search"]) + encode({"query": "SECOND"})
    )
    header, match = receive(socket)
    assert header == [204, 1203]
    assert isinstance(match, dict)
    assert match["type"] == "match"
    assert isinstance(match["resource"], dict)
    assert match["resource"]["path"] == str(root["path"]).rstrip("/") + "/small.txt"
    assert match["line"] == 1
    assert (match["start"], match["end"]) == (5, 11)
    assert match["preview"] == "firstsecond"
    header, summary = receive(socket)
    assert header == [204, 1203]
    assert isinstance(summary, dict)
    assert summary["type"] == "complete"
    assert summary["matches"] == summary["files"] == summary["oversized"] == 1
    assert summary["truncated"] is False
    socket.send_bytes(
        encode([102, 1204, "remoteFilesystem", "readFileStream"])
        + encode([match["resource"], {"position": 0, "length": 11}])
    )
    header, contents = receive(socket)
    assert header == [204, 1204]
    assert isinstance(contents, bytes)
    assert isinstance(match["start"], int)
    assert isinstance(match["end"], int)
    assert contents.decode()[match["start"] : match["end"]] == "second"
    assert receive(socket) == ([204, 1204], "end")
