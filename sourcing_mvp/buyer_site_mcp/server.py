"""A stdio MCP server exposing only the dedicated Buyer Site tools."""

import asyncio
import json
import logging
import os

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent

from ..merchant_agents import AgentProcurement, text_field
from .tools import invoke_tool, list_tools

logger = logging.getLogger(__name__)


def configured_procurement() -> AgentProcurement:
    # Stdio runs for one trusted buyer. Hosted callers use the authenticated API.
    buyer_id = text_field(os.environ.get("BUYER_ID"), "BUYER_ID (required for stdio)", 128)
    return AgentProcurement(os.environ.get("DATABASE_PATH", "sourcing_mvp.db"), buyer_id)


def create_server(procurement: AgentProcurement) -> Server:
    server = Server("buyer-site-mcp")

    @server.list_tools()
    async def tools():
        return list_tools()

    # Pydantic validation is shared with the HTTP bridge. This prevents the two
    # transports accepting different input (including bool coerced to integer).
    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict) -> CallToolResult:
        try:
            result = await asyncio.to_thread(invoke_tool, procurement, name, arguments)
        except ValueError as exc:
            return CallToolResult(
                isError=True,
                content=[TextContent(type="text", text=str(exc))],
                structuredContent={"error": {"code": "invalid_request", "message": str(exc)}},
            )
        except Exception:
            # Exceptions may contain credentials, procurement data or DB details.
            # Operational errors expose a stable, non-sensitive message only.
            logger.error("Buyer Site tool failed: %s", name)
            message = "Buyer Site operation failed; check the server configuration and retry safely."
            return CallToolResult(
                isError=True,
                content=[TextContent(type="text", text=message)],
                structuredContent={"error": {"code": "operation_failed", "message": message}},
            )
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False, allow_nan=False))],
            structuredContent=result,
        )

    return server


async def run_stdio() -> None:
    server = create_server(configured_procurement())
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())
