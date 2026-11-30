"""An MCP client that is configured with a command -- Claude Desktop, Cursor, the
``mcpServers`` block in ``docs/mcp.md`` -- starts the server itself and talks to it over
stdin and stdout. These tests start each server exactly that way."""

import asyncio
import os
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from mcp_servers.settings import McpSettings


async def _tool_names(module: str, env: dict[str, str]) -> set[str]:
    params = StdioServerParameters(
        command=sys.executable, args=["-m", module], env={**os.environ, **env}
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        # A server that is not speaking stdio never answers; fail instead of hanging.
        await asyncio.wait_for(session.initialize(), 30)
        tools = await asyncio.wait_for(session.list_tools(), 30)
        return {tool.name for tool in tools.tools}


async def test_a_client_can_spawn_the_merchant_server_and_list_its_tools(engine_db, tmp_path):
    names = await _tool_names(
        "mcp_servers.merchant",
        {
            "MERCHANT_MCP_TRANSPORT": "stdio",
            "MERCHANT_MCP_DB": engine_db("store.db"),
            "MERCHANT_MCP_MEMORY_FILE": str(tmp_path / "memory.json"),
        },
    )

    assert len(names) == 18
    assert {"stage_price_update", "apply_change"} <= names


async def test_a_client_can_spawn_the_shopping_server_and_list_its_tools(engine_db, tmp_path):
    names = await _tool_names(
        "mcp_servers.shopping",
        {
            "STOREFRONT_MCP_TRANSPORT": "stdio",
            "STOREFRONT_MCP_DB": engine_db("store.db"),
            "STOREFRONT_MCP_MEMORY_FILE": str(tmp_path / "memory.json"),
        },
    )

    assert len(names) == 13
    assert "search_products" in names


def test_the_transport_defaults_to_http_and_rejects_anything_unknown():
    assert McpSettings.shopping(env={}).transport == "http"
    assert McpSettings.merchant(env={"MERCHANT_MCP_TRANSPORT": "stdio"}).transport == "stdio"
    with pytest.raises(ValueError, match="STOREFRONT_MCP_TRANSPORT"):
        McpSettings.shopping(env={"STOREFRONT_MCP_TRANSPORT": "carrier-pigeon"})
