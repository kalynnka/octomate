"""Render real proxy resources for the browser suite without a database or network."""

import asyncio
import json
import sys
from functools import partial

from fastmcp import Client, FastMCP
from fastmcp.apps.config import UI_MIME_TYPE
from fastmcp.resources import ResourceContent, ResourceResult
from fastmcp.server.providers.addressing import hashed_backend_name
from fastmcp.server.providers.proxy import ProxyResource
from pydantic import TypeAdapter
from uuid_utils.compat import uuid7

from octomate.mcp.apps import AppProxyResource

HTML = TypeAdapter(str)


async def tool_names(namespace: str) -> dict[str, str]:
    return {
        "submit": f"personal_{namespace}_submit",
        hashed_backend_name("forms", "submit"): f"personal_{namespace}_submit",
    }


async def main() -> None:
    html = HTML.validate_json(sys.stdin.read())
    documents = []
    for namespace in ("first", "second"):
        installation_id = uuid7()
        source = ProxyResource(
            client_factory=lambda: Client(FastMCP()),
            uri="ui://form/index.html",
            name="Form",
            mime_type=UI_MIME_TYPE,
            _cached_content=ResourceResult(
                [
                    ResourceContent(
                        html.replace("INSTALLATION_ID", str(installation_id)),
                        mime_type=UI_MIME_TYPE,
                    )
                ]
            ),
        )
        resource = AppProxyResource(
            source=source,
            installation_id=installation_id,
            tool_names=partial(tool_names, namespace),
            **source.model_dump(),
        )
        result = await resource.read()
        documents.append(
            {
                "id": str(installation_id),
                "namespace": namespace,
                "html": result.contents[0].content,
            }
        )
    print(json.dumps(documents))


if __name__ == "__main__":
    asyncio.run(main())
