"""Exercise the real dedicated MCP stdio transport, not a handler imitation."""

from contextlib import asynccontextmanager
from datetime import timedelta
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from .buyer_site_mcp.tools import TOOL_NAMES

ROOT = Path(__file__).resolve().parents[1]


class BuyerSiteMCPTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.database = str(Path(self.temp.name) / "buyer.sqlite")

    def tearDown(self):
        self.temp.cleanup()

    @asynccontextmanager
    async def session(self, buyer="buyer-a"):
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "sourcing_mvp.buyer_site_mcp"],
            cwd=str(ROOT),
            env={"DATABASE_PATH": self.database, "BUYER_ID": buyer, "BUYER_MERCHANT_AGENTS_JSON": "[]"},
        )
        with open(os.devnull, "w") as errors:
            async with stdio_client(parameters, errlog=errors) as (read, write):
                async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=10)) as session:
                    await session.initialize()
                    yield session

    async def test_real_stdio_contract_persistence_and_identity(self):
        async with self.session() as client:
            tools = (await client.list_tools()).tools
            self.assertEqual({tool.name for tool in tools}, set(TOOL_NAMES))
            self.assertEqual(len(tools), 6)
            for tool in tools:
                self.assertFalse(tool.inputSchema["additionalProperties"])
                self.assertNotIn("buyer_id", tool.inputSchema["properties"])

            arguments = {"product_description": "玄武岩纤维户外面料", "requirements": {"color": "灰色"}, "idempotency_key": "site-create-1"}
            created = await client.call_tool("create_sourcing_case", arguments)
            self.assertFalse(created.isError, created.content)
            case = created.structuredContent
            self.assertEqual(case["version"], 1)
            case_id = case["case_id"]
            repeated = await client.call_tool("create_sourcing_case", arguments)
            self.assertEqual(repeated.structuredContent["case_id"], case_id)

            bad_identity = await client.call_tool("get_sourcing_case", {"case_id": case_id, "buyer_id": "buyer-b"})
            self.assertTrue(bad_identity.isError)
            self.assertEqual(bad_identity.structuredContent["error"]["code"], "invalid_request")
            no_consent = await client.call_tool("discover_merchant_agents", {"case_id": case_id, "confirm": False})
            self.assertTrue(no_consent.isError)
            no_registry = await client.call_tool("discover_merchant_agents", {"case_id": case_id, "confirm": True})
            self.assertTrue(no_registry.isError)
            wrong_type = await client.call_tool("request_merchant_quote", {"case_id": case_id, "agent_id": "a", "quantity": True, "confirm": True})
            self.assertTrue(wrong_type.isError)
            unknown = await client.call_tool("discover_suppliers", {})
            self.assertTrue(unknown.isError)

            updated = await client.call_tool("update_sourcing_case", {"case_id": case_id, "expected_version": 1, "requirements": {"color": "blue"}})
            self.assertFalse(updated.isError, updated.content)
            self.assertEqual(updated.structuredContent["version"], 2)
            stale = await client.call_tool("update_sourcing_case", {"case_id": case_id, "expected_version": 1, "requirements": {"color": "red"}})
            self.assertTrue(stale.isError)

        # A fresh server process must reopen the same durable case.
        async with self.session() as client:
            saved = await client.call_tool("get_sourcing_case", {"case_id": case_id})
            self.assertFalse(saved.isError, saved.content)
            self.assertEqual(saved.structuredContent["requirements"], {"color": "blue"})
        async with self.session("buyer-b") as client:
            denied = await client.call_tool("get_sourcing_case", {"case_id": case_id})
            self.assertTrue(denied.isError)

    def test_stdio_requires_trusted_buyer_configuration(self):
        environment = {**os.environ, "DATABASE_PATH": self.database}
        environment.pop("BUYER_ID", None)
        process = subprocess.run(
            [sys.executable, "-m", "sourcing_mvp.buyer_site_mcp"],
            input="", text=True, capture_output=True, cwd=ROOT, env=environment, timeout=10,
        )
        self.assertNotEqual(process.returncode, 0)
        self.assertIn("BUYER_ID", process.stderr)
        self.assertEqual(process.stdout, "")


if __name__ == "__main__":
    unittest.main()
