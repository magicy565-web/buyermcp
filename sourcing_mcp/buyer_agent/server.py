"""Stdio MCP for one trusted Site/visitor binding, using the canonical core."""
import asyncio
import json
import logging
import os

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent

from ..core.events import AgentError
from .service import BuyerAgent, Caller
from .tools import invoke_tool, list_tools

logger = logging.getLogger(__name__)


def configured_agent():
    values = {key: os.environ.get(key, "").strip() for key in
              ("BUYERMCP_SITE_SLUG", "BUYERMCP_SITE_TOKEN", "BUYERMCP_VISITOR_SESSION")}
    missing = [key for key, value in values.items() if not value]
    if missing:
        raise RuntimeError("Required trusted MCP configuration: " + ", ".join(missing))
    return BuyerAgent(Caller(values["BUYERMCP_SITE_SLUG"], values["BUYERMCP_SITE_TOKEN"],
                            values["BUYERMCP_VISITOR_SESSION"], values["BUYERMCP_SITE_SLUG"]))


def create_server(service):
    server = Server("buyermcp-agent", version="2.0.0.dev0")

    @server.list_tools()
    async def tools():
        return list_tools()

    @server.call_tool(validate_input=False)
    async def call_tool(name, arguments):
        try:
            result = await asyncio.to_thread(invoke_tool, service, name, arguments)
        except AgentError as error:
            result = {"error": {"code": error.code, "message": error.message}}
        except ValueError as error:
            result = {"error": {"code": "INVALID_ARGUMENTS", "message": str(error)}}
        except Exception:
            # Do not expose DB credentials, endpoint secrets or private payloads.
            logger.error("Buyer Agent operation failed: %s", name)
            result = {"error": {"code": "OPERATION_FAILED", "message": "The operation could not be completed. Check the server configuration and stored status before retrying."}}
        return CallToolResult(isError="error" in result, structuredContent=result,
                              content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False, allow_nan=False))])

    return server


async def run_stdio():
    server = create_server(configured_agent())
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main():
    asyncio.run(run_stdio())
