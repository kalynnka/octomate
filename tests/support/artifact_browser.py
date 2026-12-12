"""Database-free sandbox and live-reply server for the isolated browser suite."""

from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket

from octomate.artifacts import ArtifactSandbox

streams: dict[str, WebSocket] = {}


async def live(socket: WebSocket) -> None:
    await socket.accept()
    key = socket.query_params.get("thread_key")
    if key:
        streams[key] = socket
    try:
        async for _ in socket.iter_text():
            pass
    finally:
        if key and streams.get(key) is socket:
            del streams[key]


async def reply(request: Request) -> Response:
    socket = streams[request.path_params["thread_key"]]
    await socket.send_json({"event_kind": "reflex_awake"})
    await socket.send_json(
        {
            "event_kind": "part_start",
            "index": 0,
            "part": {"part_kind": "text", "content": "Received attachments"},
        }
    )
    return Response(status_code=202)


app = ArtifactSandbox(
    Starlette(
        routes=[
            WebSocketRoute("/api/trunkline/live", live),
            Route(
                "/api/trunkline/threads/{thread_key}/messages", reply, methods=["POST"]
            ),
        ]
    ),
    origin=AnyHttpUrl("http://127.0.0.1:8765"),
)
