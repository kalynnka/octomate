"""Script only model responses; native tools and sandbox enforcement stay real."""

import json
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Literal

from pydantic import BaseModel, Field

from octomate.types.json import JsonObject, JsonValue
from tests.integration.native_sandbox.matrix import ToolOutcome


class ProviderItem(BaseModel):
    type: str
    text: str | None = None
    content: JsonValue = None
    output: JsonValue = None
    is_error: bool = False
    call_id: str | None = None
    tool_use_id: str | None = None


class ProviderMessage(BaseModel):
    content: str | list[ProviderItem]


class ProviderRequest(BaseModel):
    input: list[ProviderItem] = Field(default_factory=list)
    messages: list[ProviderMessage] = Field(default_factory=list)
    system: str | list[JsonObject] | None = None
    instructions: str | None = None


@dataclass
class ScriptedProvider:
    api: Literal["responses", "anthropic"]
    tool: str = ""
    arguments: JsonObject = field(default_factory=dict)
    outcome: ToolOutcome | None = None
    call_id: str = "call_audit"
    custom_input: str | None = None  # Raw input for a Responses custom tool.
    prompt: str | None = None  # Distinguish the probe from background model requests.

    def events(self, request: ProviderRequest) -> list[JsonObject]:
        if self.prompt is not None and self.prompt not in request.model_dump_json():
            return replace(self, prompt=None, outcome=ToolOutcome("done")).events(
                request
            )
        items = request.input + [
            item
            for message in request.messages
            if isinstance(message.content, list)
            for item in message.content
        ]
        results = [
            item
            for item in items
            if item.type
            in {"function_call_output", "custom_tool_call_output", "tool_result"}
            and (item.call_id if self.api == "responses" else item.tool_use_id)
            == self.call_id
        ]
        if results:
            result = results[-1]
            content = result.output if self.api == "responses" else result.content
            text = content if isinstance(content, str) else json.dumps(content)
            self.outcome = ToolOutcome(text, result.is_error)
        if self.api == "anthropic":
            return self.anthropic_events()
        item: JsonObject = (
            {
                "id": "msg_audit",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "done", "annotations": []}],
            }
            if self.outcome is not None
            else {
                "id": "fc_audit",
                "type": "function_call",
                "name": self.tool,
                "call_id": self.call_id,
                "arguments": json.dumps(self.arguments),
                "status": "completed",
            }
        )
        if self.custom_input is not None and self.outcome is None:
            item = {
                "id": "custom_audit",
                "type": "custom_tool_call",
                "name": self.tool,
                "call_id": self.call_id,
                "input": self.custom_input,
                "status": "completed",
            }
        response: JsonObject = {
            "id": "resp_audit",
            "object": "response",
            "status": "in_progress",
            "output": [],
        }
        return [
            {"type": "response.created", "response": response},
            {"type": "response.output_item.added", "output_index": 0, "item": item},
            {"type": "response.output_item.done", "output_index": 0, "item": item},
            {
                "type": "response.completed",
                "response": {
                    **response,
                    "status": "completed",
                    "output": [item],
                    "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                },
            },
        ]

    def anthropic_events(self) -> list[JsonObject]:
        tool = self.outcome is None
        block: JsonObject = (
            {"type": "tool_use", "id": self.call_id, "name": self.tool, "input": {}}
            if tool
            else {"type": "text", "text": ""}
        )
        delta: JsonObject = (
            {"type": "input_json_delta", "partial_json": json.dumps(self.arguments)}
            if tool
            else {"type": "text_delta", "text": "done"}
        )
        return [
            {
                "type": "message_start",
                "message": {
                    "id": "msg_audit",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                },
            },
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {
                    "stop_reason": "tool_use" if tool else "end_turn",
                    "stop_sequence": None,
                },
                "usage": {"output_tokens": 1},
            },
            {"type": "message_stop"},
        ]


@contextmanager
def local_provider(
    state: ScriptedProvider,
    *,
    expected_api_key: str | None = None,
    authorize: Callable[[str | None, str | None], bool] | None = None,
) -> Generator[str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: str) -> None:
            pass

        def do_GET(self) -> None:
            if not self.path.endswith("/accounts/check"):
                self.send_error(404)
                return
            account = {
                "id": self.headers["ChatGPT-Account-Id"],
                "workspace_backend_origin": "https://chatgpt.com",
                "account_routing_override": "NO_CONSTRAINT",
            }
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"accounts": [account]}).encode())

        def do_POST(self) -> None:
            if authorize is not None:
                if not self.path.endswith("/responses"):
                    self.send_error(404)
                    return
                if not authorize(
                    self.headers.get("Authorization"),
                    self.headers.get("ChatGPT-Account-Id"),
                ):
                    self.send_error(401)
                    return
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if (
                expected_api_key is not None
                and self.headers.get("Authorization") != f"Bearer {expected_api_key}"
            ):
                self.send_error(401)
                return
            if self.path.endswith("count_tokens"):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"input_tokens":1}')
                return
            events = state.events(ProviderRequest.model_validate_json(body))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for event in events:
                self.wfile.write(
                    f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()
                )
            self.wfile.flush()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join(timeout=5)
