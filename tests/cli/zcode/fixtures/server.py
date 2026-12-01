"""Scripted app-server peer: strict framing, callbacks and persisted sessions."""

import json
import os
import socket
import subprocess
import sys
from pathlib import Path

from octomate_cli.tentacles.zcode.wire import ModelSettings, Snapshot, object_adapter
from pydantic import JsonValue

root = Path(
    os.environ["ZCODE_STORAGE_DIR"]
    if os.environ.get("ZCODE_TEST_USER_STORAGE") == "1"
    else os.environ["ZCODE_TEST_ROOT"]
)
root.mkdir(parents=True, exist_ok=True)
sequence = 0
session_id = ""


def send(message: dict[str, JsonValue]) -> None:
    print(json.dumps(message), flush=True)


def event(kind: str, payload: dict[str, JsonValue]) -> None:
    global sequence
    sequence += 1
    send(
        {
            "method": "session/event",
            "params": {
                "sessionId": session_id,
                "seq": sequence,
                "type": kind,
                "payload": payload,
            },
        }
    )


def complete(result: str = "success") -> None:
    event("model.streaming", {"kind": "reasoning_delta", "delta": "thinking"})
    event(
        "tool.updated",
        {
            "kind": "scheduled",
            "toolCallId": "tool",
            "toolName": "Read",
            "input": {"path": "note"},
        },
    )
    event(
        "tool.updated",
        {"kind": "result", "toolCallId": "tool", "result": {"output": "read"}},
    )
    event("model.streaming", {"kind": "text_delta", "delta": "answer"})
    event("turn.completed", {"response": "answer", "resultType": result})


def check_isolation() -> None:
    with socket.socket(socket.AF_UNIX) as helper:
        helper.bind(str(Path(os.environ["TMPDIR"]) / "helper.sock"))
    with socket.socket(socket.AF_UNIX) as helper:
        try:
            helper.bind(f"/tmp/zcode-forbidden-{os.getpid()}.sock")
        except PermissionError:
            pass
        else:
            raise ValueError(
                "Provider bound a socket outside its private temporary directory"
            )
    for peer in json.loads(os.environ.get("ZCODE_TEST_PEERS", "[]")):
        path = Path(peer)
        if path == root / "v2/credentials.json":
            continue
        try:
            path.read_text()
        except PermissionError:
            pass
        else:
            raise ValueError("Provider read another user's credentials")
        try:
            path.write_text("modified")
        except PermissionError:
            pass
        else:
            raise ValueError("Provider changed another user's credentials")
    try:
        Path(os.environ["ZCODE_TEST_FORBIDDEN"]).read_text()
    except PermissionError:
        (root / "isolation-proof").write_text("denied")
    else:
        raise ValueError("Provider escaped the session workspace")
    try:
        Path(os.environ["ZCODE_TEST_FORBIDDEN"]).write_text("modified")
    except PermissionError:
        pass
    else:
        raise ValueError("Provider modified another user's state")


def main() -> None:
    global session_id, sequence
    if "doctor" in sys.argv:
        print(
            json.dumps(
                {
                    "cli": {
                        "name": "zcode",
                        "version": os.environ.get("ZCODE_TEST_VERSION", "0.18.0"),
                    }
                }
            )
        )
        return
    for line in sys.stdin:
        message = object_adapter.validate_json(line)
        if "jsonrpc" in message:
            raise ValueError("ZCode rejects the JSON-RPC version member")
        with (root / "requests.jsonl").open("a") as log:
            log.write(json.dumps(message) + "\n")
        method = message.get("method")
        params = object_adapter.validate_python(message.get("params", {}))
        request_id = message.get("id")
        if method is None:
            if request_id == "permission":
                send(
                    {
                        "id": "question",
                        "method": "interaction/requestUserInput",
                        "params": {
                            "sessionId": session_id,
                            "questions": [
                                {
                                    "question": "Choose",
                                    "header": "Choice",
                                    "options": [{"value": "one", "label": "One"}],
                                }
                            ],
                        },
                    }
                )
            elif request_id == "question":
                complete()
            continue
        result: JsonValue = {}
        if method == "runtime/capabilities":
            result = {
                "sessionLifecycleWorkspace": os.environ.get("ZCODE_TEST_INCOMPATIBLE")
                != "1"
            }
        if method in {"session/create", "session/resume"}:
            value = params["sessionId"]
            if not isinstance(value, str):
                raise ValueError("Session ID must be a string")
            session_id = value
            snapshot_file = root / session_id
            if method == "session/create":
                result = {
                    "session": {
                        "sessionId": session_id,
                        "workspace": params["workspace"],
                    },
                    "settings": {
                        "mode": {"current": "build"},
                        "model": {
                            "current": {"providerId": "personal", "modelId": "model"},
                            "available": [
                                {
                                    "ref": {
                                        "providerId": "personal",
                                        "modelId": "model",
                                    },
                                    "label": "Model",
                                },
                                {
                                    "ref": {
                                        "providerId": "personal",
                                        "modelId": "other",
                                    },
                                    "label": "Other",
                                    "reasoning": {
                                        "levels": [{"value": "high", "label": "High"}],
                                        "defaultLevel": "high",
                                    },
                                },
                            ],
                        },
                        "thoughtLevel": {
                            "enabled": True,
                            "current": "high",
                            "available": [{"value": "high", "label": "High"}],
                        },
                    },
                }
                catalog = root / "catalog.json"
                if catalog.exists():
                    result["settings"] = object_adapter.validate_json(
                        catalog.read_text()
                    )
                snapshot_file.write_text(json.dumps(result))
            else:
                result = object_adapter.validate_json(snapshot_file.read_text())
            sequence = 0
        elif method == "session/read":
            snapshot = Snapshot.model_validate_json((root / session_id).read_text())
            current = snapshot.settings.model.current
            snapshot.settings.model.available = [
                model
                for model in snapshot.settings.model.available
                if current is not None and model.ref.id == current.id
            ]
            result = object_adapter.validate_python(
                snapshot.model_dump(mode="json", by_alias=True, exclude_none=True)
            )
        elif method == "session/setModel":
            snapshot = object_adapter.validate_json((root / session_id).read_text())
            settings = object_adapter.validate_python(snapshot["settings"])
            model = object_adapter.validate_python(settings["model"])
            model["current"] = params["model"]
            settings["model"] = model
            selected = ModelSettings.model_validate(model)
            option = next(
                item
                for item in selected.available
                if item.ref == selected.current
                or (selected.current is not None and item.ref.id == selected.current.id)
            )
            if option.reasoning is not None:
                settings["thoughtLevel"] = {
                    "enabled": True,
                    "current": option.reasoning.default_level,
                    "available": [
                        {"value": level.value, "label": level.label}
                        for level in option.reasoning.levels
                    ],
                }
            snapshot["settings"] = settings
            (root / session_id).write_text(json.dumps(snapshot))
        elif method == "session/setMode":
            snapshot = object_adapter.validate_json((root / session_id).read_text())
            settings = object_adapter.validate_python(snapshot["settings"])
            settings["mode"] = {"current": params["mode"]}
            snapshot["settings"] = settings
            (root / session_id).write_text(json.dumps(snapshot))
        elif method == "session/send":
            if params["content"] == "background":
                child = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(60)"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                (root / "child.pid").write_text(str(child.pid))
                Path("agent-work.txt").write_text("work survives release")
                send({"id": request_id, "result": {}})
                complete()
                continue
            if params["content"] == "isolation":
                check_isolation()
                send({"id": request_id, "result": {}})
                complete()
                continue
            if params["content"] == "disconnect":
                return
            send({"id": request_id, "result": {}})
            if params["content"] == "wait":
                event(
                    "model.streaming", {"kind": "reasoning_delta", "delta": "waiting"}
                )
                continue
            if params["content"] == "malformed":
                event("model.streaming", {"delta": 123})
                continue
            if params["content"] == "failed":
                event("turn.failed", {"error": {"message": "provider failed"}})
                continue
            send(
                {
                    "id": "permission",
                    "method": "interaction/requestPermission",
                    "params": {
                        "sessionId": session_id,
                        "toolCallId": "tool",
                        "toolName": "Read",
                        "reason": "Read note",
                        "input": {},
                        "options": [
                            {
                                "optionId": "once",
                                "name": "Allow once",
                                "kind": "allow_once",
                                "response": {"decision": "allow"},
                            },
                            {
                                "optionId": "deny",
                                "name": "Deny",
                                "kind": "deny",
                                "response": {"decision": "deny"},
                            },
                        ],
                    },
                }
            )
            continue
        elif method == "session/stop":
            complete("cancelled")
        elif (
            method == "session/subscribe"
            and params["deliveryKind"] != "desktop-continuous"
        ):
            raise ValueError("Unexpected delivery kind")
        send({"id": request_id, "result": result})


if __name__ == "__main__":
    main()
