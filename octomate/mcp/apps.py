"""Keep upstream app HTML intact while binding its callbacks to an installation."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from pathlib import Path

from fastmcp.apps.config import UI_MIME_TYPE
from fastmcp.resources import Resource
from fastmcp.resources.base import InputRequiredResourceResult, ResourceResult
from fastmcp.server.providers.proxy import ProxyResource
from pydantic import UUID7, BaseModel, Field

APP_BRIDGE = (
    Path(__file__).parent.parent / "static" / "mcp" / "app-bridge.js"
).read_text()
APP_RESOURCE_SCHEME = "octomate-mcp://"


class McpAppRequestMeta(BaseModel):
    """Bind a proxied app callback to the installation that supplied its view."""

    installation_id: UUID7 = Field(
        alias="octomate/installationId",
        description="Originating installation; never resolves a replacement by name.",
    )


class AppProxyResource(Resource):
    """Retain FastMCP's resource transport and adapt only executable UI documents."""

    source: ProxyResource = Field(exclude=True)
    installation_id: UUID7
    tool_names: Callable[[], Awaitable[dict[str, str]]] = Field(exclude=True)

    async def read(self) -> ResourceResult:
        result = await self.source.read()
        if isinstance(result, InputRequiredResourceResult) or not any(
            item.mime_type == UI_MIME_TYPE for item in result.contents
        ):
            return result
        names = await self.tool_names()
        contents = []
        for item in result.contents:
            if item.mime_type != UI_MIME_TYPE:
                contents.append(item)
                continue
            html = (
                item.content.decode("utf-8")
                if isinstance(item.content, bytes)
                else item.content
            )
            config = json.dumps(
                {
                    "installationId": str(self.installation_id),
                    "toolNames": names,
                    "resourcePrefix": f"{APP_RESOURCE_SCHEME}{self.installation_id}/",
                    "html": html,
                }
            ).replace("<", "\\u003c")
            wrapped = (
                '<!doctype html><html><head><meta charset="utf-8">'
                "<style>html,body{margin:0;width:100%;height:100%}"
                "iframe{display:block;border:0;width:100%;height:100%}</style>"
                '</head><body><script id="octomate-app" type="application/json">'
                f"{config}</script><script>{APP_BRIDGE}</script></body></html>"
            )
            contents.append(
                item.model_copy(
                    update={
                        "content": wrapped.encode("utf-8")
                        if isinstance(item.content, bytes)
                        else wrapped
                    }
                )
            )
        return result.model_copy(update={"contents": contents})
