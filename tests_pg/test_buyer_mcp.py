"""Real MCP client/server subprocesses sharing the canonical test PostgreSQL."""
import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
import os
import json
from pathlib import Path
import subprocess
import sys
import uuid

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from sourcing_mcp.buyer_agent.tools import TOOL_NAMES
from sourcing_mcp.core import db

from .conftest import BASE, SLUG, TOKEN, WOOL, count, new_session, ops_login
from .test_merchant_qualification import enrolled

ROOT = Path(__file__).resolve().parents[1]


@asynccontextmanager
async def mcp_session(session_id, *, token=TOKEN, fixture_path=None, registry=None):
    environment = {"DATABASE_URL": db.database_url(), "APP_ENV": "test",
                   "BUYERMCP_SITE_SLUG": SLUG, "BUYERMCP_SITE_TOKEN": token,
                   "BUYERMCP_VISITOR_SESSION": session_id, "BUYER_MERCHANT_AGENTS_JSON": "[]"}
    module = "sourcing_mcp.buyer_agent"
    if fixture_path is not None:
        module = "tests_pg.merchant_fixture"
        environment.update({"BUYERMCP_TEST_MERCHANT_DB": str(fixture_path), "ALLOW_FIXTURE_SUPPLIERS": "1",
                            "BUYERMCP_MERCHANT_ENABLED": "1", "FIXTURE_MERCHANT_TOKEN": "x" * 32,
                            "BUYER_MERCHANT_AGENTS_JSON": json.dumps([
                                {key: value for key, value in agent.items() if key != "token"} |
                                {"enabled": True, "verified": True, "token_env": "FIXTURE_MERCHANT_TOKEN"}
                                for agent in registry.values()])})
    parameters = StdioServerParameters(
        command=sys.executable, args=["-m", module], cwd=str(ROOT), env=environment,
    )
    with open(os.devnull, "w") as errors:
        async with stdio_client(parameters, errlog=errors) as (read, write):
            async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=20)) as client:
                await client.initialize()
                yield client


def test_stdio_case_is_the_same_case_visible_to_site(harness):
    http, _, _ = harness
    owner, stranger = new_session(http), new_session(http)

    async def exercise():
        async with mcp_session(owner["X-Visitor-Session"]) as client:
            tools = (await client.list_tools()).tools
            assert {tool.name for tool in tools} == set(TOOL_NAMES)
            for tool in tools:
                assert tool.inputSchema["additionalProperties"] is False
                assert not {"buyer_id", "visitor_session", "site_token", "endpoint"}.intersection(tool.inputSchema["properties"])
            draft_result = await client.call_tool("prepare_sourcing_draft", {
                "message": "200 m for a hotel in Shanghai, can we get a sample first?", "product_context": WOOL})
            assert not draft_result.isError, draft_result.content
            draft = draft_result.structuredContent["draft"]
            assert count("project") == 0
            parameters = {"draft_id": draft["id"], "revision": draft["revision"], "idempotency_key": str(uuid.uuid4())}
            created = await client.call_tool("create_sourcing_case", parameters)
            assert not created.isError, created.content
            case = created.structuredContent["case"]
            replay = await client.call_tool("create_sourcing_case", parameters)
            assert not replay.isError and replay.structuredContent["replay"] is True
            assert replay.structuredContent["case"]["id"] == case["id"]
            assert count("project") == count("rfq") == 1
            assert count("agent_mandate") == count("rfq_dispatch") == 0
            visible = http.get(f"{BASE}/cases/{case['id']}", headers=owner)
            assert visible.status_code == 200 and visible.json()["case"] == case
            invalid = await client.call_tool("get_sourcing_case", {"case_id": case["id"], "buyer_id": "someone-else"})
            assert invalid.isError and invalid.structuredContent["error"]["code"] == "INVALID_ARGUMENTS"
            invalid_revision = await client.call_tool("create_sourcing_case", {**parameters, "revision": True})
            assert invalid_revision.isError
            unknown = await client.call_tool("send_rfq", {})
            assert unknown.isError
        # A fresh process must reopen the same Postgres record.
        async with mcp_session(owner["X-Visitor-Session"]) as client:
            reopened = await client.call_tool("get_sourcing_case", {"case_id": case["id"]})
            assert not reopened.isError and reopened.structuredContent["case"] == case
        async with mcp_session(stranger["X-Visitor-Session"]) as client:
            denied = await client.call_tool("get_sourcing_case", {"case_id": case["id"]})
            assert denied.isError and denied.structuredContent["error"]["code"] == "CASE_NOT_FOUND"
        async with mcp_session(owner["X-Visitor-Session"], token="wrong-token") as client:
            denied = await client.call_tool("get_sourcing_case", {"case_id": case["id"]})
            assert denied.isError and denied.structuredContent["error"]["code"] == "UNAUTHORIZED"

    asyncio.run(exercise())


def test_stdio_refuses_missing_trusted_identity_without_stdout():
    environment = {key: value for key, value in os.environ.items() if not key.startswith("BUYERMCP_")}
    process = subprocess.run([sys.executable, "-m", "sourcing_mcp.buyer_agent"], input="", text=True,
                             capture_output=True, env=environment, cwd=ROOT, timeout=15)
    assert process.returncode != 0
    assert "BUYERMCP_SITE_SLUG" in process.stderr and "BUYERMCP_VISITOR_SESSION" in process.stderr
    assert process.stdout == ""


def test_stdio_full_merchant_flow_and_site_quote_release(enrolled, tmp_path, monkeypatch):
    from .merchant_fixture import authorize_quote_fixture
    from sourcing_mcp.core import merchant_sourcing
    authorize_quote_fixture(enrolled)
    http, headers, case_id, supplier, mandate, _, _, registry, _ = enrolled
    monkeypatch.setattr(merchant_sourcing, "load_agents", lambda: registry)
    csrf = ops_login(http)

    async def exercise():
        async with mcp_session(headers["X-Visitor-Session"], fixture_path=tmp_path / "merchant.sqlite",
                               registry=registry) as client:
            async def call(name, data):
                result = await client.call_tool(name, data)
                assert not result.isError, result.content
                return result.structuredContent
            await call("discover_merchant_agents", {"case_id": case_id, "mandate_id": mandate})
            preview = await call("preview_merchant_qualification", {
                "case_id": case_id, "supplier_id": supplier, "mandate_id": mandate})
            qualification = await call("confirm_merchant_qualification", {
                "case_id": case_id, "qualification_id": preview["qualification_id"],
                "confirmation_hash": preview["confirmation_hash"]})
            assert qualification["status"] == "match"
            approval = http.post(f"/ops/cases/{case_id}/approve", data={"csrf": csrf, "supplier_ids": [supplier]},
                                 follow_redirects=False)
            assert approval.status_code == 303, approval.text
            quote = await call("preview_merchant_quote", {"case_id": case_id,
                                                        "qualification_id": preview["qualification_id"]})
            dispatch_id = quote["dispatch_id"]
            confirmation = {"case_id": case_id, "dispatch_id": dispatch_id,
                            "confirmation_hash": quote["confirmation_hash"]}
            pending = await call("request_merchant_quote", confirmation)
            assert pending["status"] == "pending"
            assert await call("request_merchant_quote", confirmation) == pending
            tracked = await call("track_merchant_quote", {"case_id": case_id, "dispatch_id": dispatch_id})
            assert tracked["status"] == "quoted" and "34.25" not in json.dumps(tracked)
            assert (await call("get_sourcing_case", {"case_id": case_id}))["case"]["quotes"] == []
            with db.connect() as conn:
                quote_id = conn.execute("SELECT id FROM quote WHERE dispatch_id=%s", (dispatch_id,)).fetchone()["id"]
                assert conn.execute("SELECT merchant_attempts FROM rfq_dispatch WHERE id=%s", (dispatch_id,)).fetchone()["merchant_attempts"] == 1
            assert http.post(f"/ops/quotes/{quote_id}/release", data={"csrf": csrf}, follow_redirects=False).status_code == 303
            final = (await call("get_sourcing_case", {"case_id": case_id}))["case"]
            assert final["quotes"][0]["unit_price"] == "34.25"
            assert http.get(f"{BASE}/cases/{case_id}", headers=headers).json()["case"] == final

    asyncio.run(exercise())
