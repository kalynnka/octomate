"""HTML visualization and MCP App artifact capture for Codex turns."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from fastapi import UploadFile
from octomate_protocol.visualizations import VISUALIZATION_REFERENCE, HtmlReference
from openai_codex.generated.v2_all import (
    AgentMessageThreadItem,
    ItemCompletedNotification,
    McpToolCallThreadItem,
)
from openai_codex.models import Notification
from pydantic import UUID7
from starlette.datastructures import Headers

from octomate.events import ArtifactAvailableEvent
from octomate.schemas.artifacts import (
    CapturedMcpAppSource,
    HtmlArtifact,
    McpAppArtifact,
)
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.mcp import McpAppInvocation, NativeAppCall
from octomate.types.json import JsonObject

if TYPE_CHECKING:
    from octomate.managers.gateway import OctomateSession
    from octomate.schemas.workspaces import Workspace
    from tentacles.codex.base import CodexTentacle


class CodexArtifacts:
    """Capture MCP App UIs and referenced HTML visualizations from Codex items."""

    agent: CodexTentacle

    def __init__(self, agent: CodexTentacle) -> None:
        self.agent = agent

    def extract_mcp_app_call_identity(self, meta: JsonObject) -> NativeAppCall | None:
        match meta:
            case {
                "threadId": str() as session,
                "callId": str() as call,
                "x-codex-turn-metadata": {"turn_id": str() as turn},
            } if session and call and turn:
                item = meta.get("itemId")
                return NativeAppCall(
                    agent_id=self.agent.id,
                    session_id=session,
                    run_id=turn,
                    call_id=call,
                    item_id=item if isinstance(item, str) else None,
                )
            case _:
                return None

    async def capture_mcp_app(
        self,
        payload: ItemCompletedNotification,
        *,
        session: OctomateSession | None,
        address: ChannelAddress,
        thread_id: UUID7,
    ) -> list[ArtifactAvailableEvent]:
        """Capture a Codex-owned app's UI and complete invocation for offline replay.

        Octomate's MCP proxy already captures its own apps. Read other resources
        through the originating Codex connection, retaining the UI policy while
        keeping HTML in owned file storage. No tools are executed during capture.
        """
        item = payload.item.root
        if (
            not isinstance(item, McpToolCallThreadItem)
            or item.server == "octomate_driven"
        ):
            return []
        resource = await self.agent.ink.app_resource(payload.thread_id, item)
        if resource is None:
            return []
        if (
            session is None
            or session.user_profile is None
            or session.user_profile.user_id is None
        ):
            raise ValueError("MCP app capture requires a registered artifact owner")
        channel = session.channels.get(address.channel_tentacle_id)
        if channel is None:
            raise ValueError("MCP app capture requires the run's channel")
        if item.result is None:
            raise ValueError("MCP app capture requires a completed tool result")
        invocation = McpAppInvocation.model_validate(
            {
                "provider_name": item.server,
                "resource_uri": resource.uri,
                "arguments": item.arguments,
                "result": item.result.model_dump(mode="json", by_alias=True),
            }
        )
        with BytesIO(resource.html.encode("utf-8")) as source:
            stored = await self.agent.deps.files.write(
                UploadFile(
                    source,
                    filename="widget.html",
                    headers=Headers({"content-type": "text/html; charset=utf-8"}),
                ),
                owner_id=session.user_profile.user_id,
            )
        message = await self.agent.deps.threads.record_artifact(
            thread_id,
            McpAppArtifact(
                owner_id=session.user_profile.user_id,
                title=item.tool,
                source=CapturedMcpAppSource(file_id=stored.id, ui=resource.ui),
                invocation=invocation,
            ),
            sender=channel.self_profile,
            agent_tentacle_id=self.agent.id,
        )
        return [
            ArtifactAvailableEvent(
                message_id=message.id, artifact_id=message.artifact_id
            )
        ]

    @staticmethod
    async def read_html(workspace: Workspace, reference: HtmlReference) -> bytes:
        """Read a bounded UTF-8 HTML file through the workspace without following links."""
        if not reference.path.is_absolute() or reference.path.suffix.lower() != ".html":
            raise ValueError("Visualization must be an HTML file inside the workspace")
        source = workspace.reference(str(reference.path))
        mount = workspace.mounts[source.volume_id]
        path = mount.resolve(source.relative_path)
        filesystem = workspace.habitat.filesystem
        root = PurePosixPath(await filesystem.realpath(str(mount.root)))
        resolved = PurePosixPath(await filesystem.realpath(str(path)))
        if resolved != root / path.relative_to(mount.root):
            raise PermissionError("Visualization must not follow symbolic links")
        data = bytearray()
        async with workspace.open_file(source) as attachment:
            if attachment.size > 1_000_000:
                raise ValueError("Visualization exceeds 1 MB")
            async for chunk in attachment.chunks:
                data.extend(chunk)
                if len(data) > 1_000_000:
                    raise ValueError("Visualization exceeds 1 MB")
        raw = bytes(data)
        if not raw.decode("utf-8").strip():
            raise ValueError("Visualization must be nonempty")
        return raw

    async def capture_html(
        self,
        notification: Notification,
        *,
        workspace: Workspace,
        session: OctomateSession | None,
        address: ChannelAddress,
        thread_id: UUID7,
    ) -> list[ArtifactAvailableEvent]:
        """Snapshot explicitly referenced HTML before the driven workspace closes.

        Ownership comes from the run's authenticated session, never the reference.
        Invalid references fail the run; raw paths are not fetched by the browser.
        """
        payload = notification.payload
        if not isinstance(payload, ItemCompletedNotification):
            return []
        item = payload.item.root
        if not isinstance(item, AgentMessageThreadItem):
            return []
        references = list(VISUALIZATION_REFERENCE.finditer(item.text))
        if not references:
            return []
        if (
            session is None
            or session.user_profile is None
            or session.user_profile.user_id is None
        ):
            raise ValueError("HTML capture requires a registered artifact owner")
        channel = session.channels.get(address.channel_tentacle_id)
        if channel is None:
            raise ValueError("HTML capture requires the run's channel")
        events: list[ArtifactAvailableEvent] = []
        captured: set[Path] = set()
        for match in references:
            reference = HtmlReference.model_validate_json(match[1])
            if reference.path in captured:
                continue
            raw = await self.read_html(workspace, reference)
            with BytesIO(raw) as source:
                uploaded = UploadFile(
                    source,
                    filename=reference.path.name,
                    headers=Headers({"content-type": "text/html; charset=utf-8"}),
                )
                stored = await self.agent.deps.files.write(
                    uploaded, owner_id=session.user_profile.user_id
                )
            message = await self.agent.deps.threads.record_artifact(
                thread_id,
                HtmlArtifact(
                    owner_id=session.user_profile.user_id,
                    title=reference.title or reference.path.stem,
                    mode=reference.mode,
                    file_id=stored.id,
                ),
                sender=channel.self_profile,
                agent_tentacle_id=self.agent.id,
            )
            captured.add(reference.path)
            events.append(
                ArtifactAvailableEvent(
                    message_id=message.id, artifact_id=message.artifact_id
                )
            )
        return events
