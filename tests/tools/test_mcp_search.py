import asyncio
from typing import Literal

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.tools import Tool
from mcp.types import TextContent
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.config import OctomateConfig
from octomate.mcp.gateway import CLIENT_HEADER
from octomate.mcp.proxy import SEARCH_MCP_TOOLS, ToolSearch
from tests.support.agents import FakeAgent
from tests.support.users import a_api_key, a_user, auth_config
from tests.tools.test_mcp import ENCRYPTION_KEY
from tests.tools.test_mcp_manager import connected, install_request
from tests.tools.test_mcp_proxy import TOOL_LIST
from tests.tools.test_mcp_serving import over, served


async def test_ranked_search_bounds_a_large_catalog_and_preserves_definitions() -> None:
    server = FastMCP("large-catalog", transforms=[ToolSearch()])

    def record(record_id: str) -> str:
        return record_id

    for index in range(287):
        server.add_tool(
            Tool.from_function(
                record, name=f"record_{index}", description="Read a generic record."
            )
        )

    @server.tool(
        description="Find overdue invoices for a customer.",
        annotations={"readOnlyHint": True},
        meta={"ui": {"resourceUri": "ui://invoices/view", "visibility": ["model"]}},
    )
    def find_invoices(customer_id: str, limit: int = 10) -> dict[str, str | int]:
        return {"customer_id": customer_id, "limit": limit}

    @server.tool(description="List invoices.")
    def list_invoices() -> list[str]:
        return []

    @server.tool(
        description="Overdue invoices overdue invoices.",
        meta={"ui": {"visibility": ["app"]}},
    )
    def pay_invoices() -> str:
        return "paid"

    async with Client(server, cache=False) as client:
        catalog = {tool.name: tool for tool in await client.list_tools()}
        assert len(catalog) == 291
        annotations = catalog[SEARCH_MCP_TOOLS].annotations
        assert annotations is not None
        assert annotations.read_only_hint

        ranked = await client.call_tool(SEARCH_MCP_TOOLS, {"query": "overdue invoices"})
        [content] = ranked.content
        assert isinstance(content, TextContent)
        definitions = TOOL_LIST.validate_json(content.text)
        assert definitions == [catalog["find_invoices"], catalog["list_invoices"]]
        assert ranked.structured_content is not None
        assert (
            TOOL_LIST.validate_python(ranked.structured_content["result"])
            == definitions
        )
        assert not (
            await client.call_tool(SEARCH_MCP_TOOLS, {"query": "search tools"})
        ).content

        for arguments in (
            {"pattern": "record"},
            {"query": "record"},
            {"query": "record", "pattern": "record"},
        ):
            found = await client.call_tool(SEARCH_MCP_TOOLS, arguments)
            [content] = found.content
            assert isinstance(content, TextContent)
            definitions = TOOL_LIST.validate_json(content.text)
            assert len(definitions) == 5
            assert found.structured_content is not None
            assert (
                TOOL_LIST.validate_python(found.structured_content["result"])
                == definitions
            )
            assert all(
                definition == catalog[definition.name] for definition in definitions
            )

        called = await client.call_tool("find_invoices", {"customer_id": "customer"})
        assert called.structured_content == {"customer_id": "customer", "limit": 10}


async def test_combined_search_filters_before_ranking_and_limiting() -> None:
    server = FastMCP("combined-search", transforms=[ToolSearch()])

    def record() -> str:
        return "record"

    for index in range(6):
        server.add_tool(
            Tool.from_function(
                record, name=f"candidate_{index}", description="Read a generic record."
            )
        )
    server.add_tool(
        Tool.from_function(
            record, name="candidate_last", description="Find overdue invoices."
        )
    )
    server.add_tool(
        Tool.from_function(
            record, name="excluded", description="Find overdue invoices."
        )
    )

    async with Client(server, cache=False) as client:
        catalog = {tool.name: tool for tool in await client.list_tools()}
        found = await client.call_tool(SEARCH_MCP_TOOLS, {"pattern": "^candidate_"})
        [content] = found.content
        assert isinstance(content, TextContent)
        assert "candidate_last" not in {
            tool.name for tool in TOOL_LIST.validate_json(content.text)
        }

        found = await client.call_tool(
            SEARCH_MCP_TOOLS,
            {"query": "overdue invoices", "pattern": "^candidate_"},
        )
        [content] = found.content
        assert isinstance(content, TextContent)
        assert TOOL_LIST.validate_json(content.text) == [catalog["candidate_last"]]

        with pytest.raises(ToolError, match="Provide query, pattern, or both"):
            await client.call_tool(SEARCH_MCP_TOOLS, {})
        for arguments in (
            {"query": ""},
            {"pattern": "["},
            {"query": "overdue invoices", "pattern": "(?=candidate)"},
        ):
            assert not (await client.call_tool(SEARCH_MCP_TOOLS, arguments)).content


@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"])
@pytest.mark.parametrize(
    "arguments",
    [
        {"pattern": "confidential"},
        {"query": "confidential"},
        {"query": "confidential", "pattern": "search_records"},
    ],
)
async def test_shared_search_keeps_concurrent_owners_and_disabled_catalogs_separate(
    in_memory_engine: AsyncEngine,
    mode: Literal["legacy", "2026-07-28"],
    arguments: dict[str, str],
) -> None:
    host = Octomate(
        config=OctomateConfig(auth=auth_config()), oauth_encryption_key=ENCRYPTION_KEY
    )
    host.connect(FakeAgent(id="codex", octomate=host))
    alice, bob = await a_user("alice"), await a_user("bob")
    instances = []
    for user in (alice, bob):
        await a_api_key(user, f"{user.name}-client")
        instances.append(
            await host.mcp.install(
                user.id,
                install_request(user.name).model_copy(update={"namespace": user.name}),
            )
        )
    upstream = FastMCP("owner-tools")

    @upstream.tool(description="Find confidential records.")
    def search_records() -> list[str]:
        return []

    async def search(owner: str, *, enabled: bool = True) -> None:
        async with over(
            host,
            host,
            {"Authorization": f"Bearer {owner}-client", CLIENT_HEADER: "codex"},
            mode=mode,
        ) as client:
            found = await client.call_tool(SEARCH_MCP_TOOLS, arguments)
            if not enabled:
                assert not found.content
                return
            [content] = found.content
            assert isinstance(content, TextContent)
            [definition] = TOOL_LIST.validate_json(content.text)
            assert definition.name == f"personal_{owner}_search_records"

    async with served(host), connected(host.mcp, upstream):
        for owner in ("alice", "bob", "alice"):
            await search(owner)
        async with asyncio.TaskGroup() as tasks:
            for owner in ("alice", "bob", "alice", "bob"):
                tasks.create_task(search(owner))
        await host.mcp.disable(alice.id, instances[0].id)
        await search("alice", enabled=False)
        await search("bob")
        await host.mcp.enable(alice.id, instances[0].id)
        await search("alice")
